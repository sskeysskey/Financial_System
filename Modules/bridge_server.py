#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地极简 HTTP 桥接服务器 v8
    - 针对 Chrome 非激活页面提供主动 Tab 寻找、激活与置顶服务
    - 智能保障远程自动化链路不冻结
"""
import sys
import os
import re
import json
import time
import shutil
import tempfile
import threading
import subprocess
from collections import OrderedDict
from datetime import date, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

PORT = 18888
USER_HOME = os.path.expanduser("~")
BASE_CODING_DIR = os.path.join(USER_HOME, "Coding")
STOCK_CHART_PY = os.path.join(BASE_CODING_DIR, "Financial_System", "Query", "Stock_Chart.py")
MODULES_DIR = os.path.join(BASE_CODING_DIR, "Financial_System", "Modules")
POSITIONS_JSON_PATH = os.path.join(MODULES_DIR, "firstrade_positions.json")
ORDERS_JSON_PATH = os.path.join(MODULES_DIR, "firstrade_orders.json")
WATCHLIST_JSON_PATH = os.path.join(MODULES_DIR, "firstrade_watchlist_earning.json")   # ★ v10.1 改名
TRADE_LOG_PATH = os.path.join(MODULES_DIR, "firstrade_trade_log.jsonl")               # ★ 快速交易审计日志
_TRADE_LOG_LOCK = threading.Lock()
WL_MEMBERSHIP_JSON_PATH = os.path.join(MODULES_DIR, "firstrade_wl_membership.json")
LIVE_QUOTES_JSON_PATH = os.path.join(MODULES_DIR, "firstrade_quotes_live.json")   # ★ G 键实时取数
LIVE_QUOTES_MAX = 600
LIVE_QUOTES_MAX_AGE_H = float(os.environ.get("FT_LIVE_MAX_AGE_H", "48"))          # 实时取数缓存最长保留
TRADE_LOG_MAX_BYTES = int(os.environ.get("FT_TRADE_LOG_MAX_BYTES", str(1024 * 1024)))  # 交易日志超过 1MB 就裁剪
QUOTE_FRESH_MIN = float(os.environ.get("FT_QUOTE_FRESH_MIN", "30"))   # ★ G 键缓存有效期（分钟）
_LAST_AGENT_VISIBLE = [False]
_QUOTE_SRC_LABEL = {"positions": "持仓页", "group": "自选分组", "current": "当前分组",
                    "earning": "Earning 快照", "live": "实时取数"}
_LIVE_LOCK = threading.Lock()
MEMBER_RECENT_MAX = 200
_MEM_LOCK = threading.Lock()
_GROUP_TAIL = re.compile(r"[（(]\s*\d+\s*[）)]\s*$")
SECTORS_ALL_PATH = os.path.join(MODULES_DIR, "Sectors_All.json")

EARNINGS_RELEASE_PATH = os.path.join(BASE_CODING_DIR, "News", "Earnings_Release_new.txt")

ENABLE_SECTORS_SOURCE = False
DEFAULT_WL_SOURCE = "earnings"

SECTOR_GROUPS_FOR_WATCHLIST = [
    "Basic_Materials", "Communication_Services", "Consumer_Cyclical",
    "Consumer_Defensive", "Energy", "Financial_Services", "Healthcare",
    "Industrials", "Real_Estate", "Technology", "Utilities",
]

WATCHLIST_URL = "https://invest.firstrade.com/app/watchlist"
WATCHLIST_URL_MATCH = "invest.firstrade.com/app/watchlist"
WATCHLIST_GROUPS = ["Earning", "Earning1", "Earning2", "Earning3", "买", "买买", "Must", "卖卖卖", "Wrong"]

TASK_TTL = 600
TASK_LEASE = 90
AGENT_ALIVE_SEC = 8

_TASKS = OrderedDict()
_TASK_LOCK = threading.Lock()
_TASK_SEQ = [0]
_LAST_AGENT_POLL = [0.0]

ORDER_LEAN_FIELDS = ("symbol", "side", "date", "quantity", "amount", "price", "st")
ORDER_EXTRA_FIELDS = ("order_id", "side_text", "datetime", "status", "price_type",
                      "duration", "instruction", "amount_source", "quantity_text", "raw")
ORDER_VERBOSE_DEFAULT = os.environ.get("FT_ORDER_VERBOSE", "") == "1"

# ---------- 持仓 LEAN schema ----------
POSITION_LEAN_FIELDS = ("symbol", "quantity", "cost", "avg_cost", "market_value",
                        "last_price", "day_change", "day_change_amount",
                        "gainloss", "gainloss_amount", "allocation")
POSITION_JUNK_KEYS = ("raw", "dayTrend", "trend", "chart", "sparkline",
                      "updated_at", "row_id", "actions", "menu")
POSITION_MAX_VALUE_LEN = 40
POSITION_VERBOSE_DEFAULT = os.environ.get("FT_POSITION_VERBOSE", "") == "1"

_ST_FILL = re.compile(r"已成交|已执行|成交|filled|executed|partial", re.I)
_ST_CANCEL = re.compile(r"取消|撤销|撤单|拒绝|失效|过期|无效|作废|cancel|reject|expire|void", re.I)
_ST_PEND = re.compile(r"待|挂单|未成交|排队|已提交|open|pending|queued|working|accept", re.I)

PYTHON_EXEC = os.environ.get("FT_PYTHON") or sys.executable

_FILE_LOCK = threading.Lock()
_ORDER_LOCK = threading.Lock()
_WL_LOCK = threading.Lock()


def _log(msg):
    print(f"[ChartBridge] {msg}", flush=True)


def _atomic_write(path, obj, backup=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if backup and os.path.exists(path):
        try:
            shutil.copy2(path, path + ".bak")
        except Exception as e:
            _log(f"备份失败(忽略): {e}")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _load_json(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        _log(f"读取 {os.path.basename(path)} 失败: {e}")
        return {}


def _file_size(path):
    try:
        return os.path.getsize(path)
    except Exception:
        return 0

def append_trade_log(rec):
    """追加交易审计日志；超过 TRADE_LOG_MAX_BYTES 时只保留最近一半体积的行（原子替换）"""
    os.makedirs(MODULES_DIR, exist_ok=True)
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with _TRADE_LOG_LOCK:
        with open(TRADE_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
        if _file_size(TRADE_LOG_PATH) <= TRADE_LOG_MAX_BYTES:
            return
        try:
            with open(TRADE_LOG_PATH, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
            keep, size = [], 0
            for ln in reversed(lines):
                size += len(ln.encode("utf-8"))
                if size > TRADE_LOG_MAX_BYTES // 2:
                    break
                keep.append(ln)
            keep.reverse()
            tmp = TRADE_LOG_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(keep)
            os.replace(tmp, TRADE_LOG_PATH)
            _log(f"[交易日志] 已裁剪：{len(lines)} → {len(keep)} 行")
        except Exception as e:
            _log(f"[交易日志] 裁剪失败(忽略): {e}")

def _gc_tasks_locked():
    now = time.time()
    for tid in list(_TASKS.keys()):
        t = _TASKS[tid]
        lease = float(t.get("lease") or TASK_LEASE)
        ttl = float(t.get("ttl") or TASK_TTL)
        pending_ttl = t.get("pending_ttl")
        if t["status"] == "taken" and (now - t["taken_at"]) > lease:
            if t.get("action") == "trade":
                # ★ 交易 at-most-once：绝不重新排队，避免重复下单
                t["status"] = "error"
                t["result"] = {"ok": False, "finished_at": now, "data": {},
                               "message": "交易任务执行超时：为防重复下单不会重试，请到订单页核对是否已成交"}
                t["event"].set()
                _log(f"[任务] 交易 {tid} 超时，已判失败（不重排）")
            else:
                t["status"] = "pending"
                _log(f"[任务] {tid} 租约超时，重新排队")
        if pending_ttl and t["status"] == "pending" and (now - t["created_at"]) > float(pending_ttl):
            t["status"] = "error"
            t["result"] = {"ok": False, "finished_at": now, "data": {},
                           "message": "浏览器未在规定时间内领取任务，已作废（未执行）"}
            t["event"].set()
        if (now - t["created_at"]) > ttl:
            t["event"].set()
            _TASKS.pop(tid, None)


def _task_public(t):
    return {k: v for k, v in t.items() if k != "event"}


def new_task(action, symbol, group, extra=None):
    with _TASK_LOCK:
        _TASK_SEQ[0] += 1
        tid = "t%d_%d" % (int(time.time() * 1000), _TASK_SEQ[0])
        t = {
            "id": tid, "action": action, "symbol": symbol, "group": group,
            "status": "pending", "created_at": time.time(), "taken_at": 0.0,
            "result": None, "event": threading.Event(),
        }
        if extra:
            t.update(extra)
        _TASKS[tid] = t
        _gc_tasks_locked()
    return t


def take_tasks(limit=3):
    out = []
    with _TASK_LOCK:
        _gc_tasks_locked()
        for t in _TASKS.values():
            if t["status"] != "pending":
                continue
            t["status"] = "taken"
            t["taken_at"] = time.time()
            out.append({"id": t["id"], "action": t["action"],
                        "symbol": t["symbol"], "group": t["group"],
                        "groups": t.get("groups"),
                        "params": t.get("params"),
                        "restore": bool(t.get("restore", True))})
            if len(out) >= max(1, limit):
                break
    return out

def find_active_task(action, symbol=None, group=None):
    with _TASK_LOCK:
        _gc_tasks_locked()
        for t in _TASKS.values():
            if t["action"] != action or t["status"] not in ("pending", "taken"):
                continue
            if symbol is not None and _sym_key(t.get("symbol")) != _sym_key(symbol):
                continue
            if group is not None and _clean_group(t.get("group")) != _clean_group(group):
                continue
            return t
    return None

def finish_task(tid, ok, message, data=None):
    with _TASK_LOCK:
        t = _TASKS.get(str(tid))
        if not t:
            return False
        t["status"] = "done" if ok else "error"
        t["result"] = {"ok": bool(ok), "message": message or "",
                       "data": data or {}, "finished_at": time.time()}
        t["event"].set()
    return True


def pending_count():
    with _TASK_LOCK:
        return sum(1 for t in _TASKS.values() if t["status"] in ("pending", "taken"))

# ---------------------------------------------------------------------------
# ★ 全自动流程状态机（Ctrl+3）：Firstrade_auto.py ⇄ bridge ⇄ 浏览器插件
#   pending → login ⇄ need_manual → running → done / failed
# ---------------------------------------------------------------------------
_AUTO_LOCK = threading.Lock()
_AUTO = {"id": "", "state": "idle", "detail": "", "steps": [], "ok": None,
         "created_at": 0.0, "updated_at": 0.0}
AUTO_ACTIVE = ("pending", "login", "need_manual", "running")
AUTO_TERMINAL = ("done", "failed")
AUTO_STALE_SEC = 150          # 进行中的任务超过这么久没有心跳 → 视为死掉，允许重新开始


def _auto_snap():
    d = dict(_AUTO)
    d["steps"] = list(_AUTO.get("steps") or [])
    return d


def auto_new(force=False):
    with _AUTO_LOCK:
        now = time.time()
        if (not force and _AUTO["state"] in AUTO_ACTIVE
                and now - _AUTO["updated_at"] < AUTO_STALE_SEC):
            return False, _auto_snap()
        _AUTO.update({"id": "a%d" % int(now * 1000), "state": "pending",
                      "detail": "等待浏览器插件接管…", "steps": [], "ok": None,
                      "created_at": now, "updated_at": now})
        _log(f"[自动] 新任务 {_AUTO['id']}")
        return True, _auto_snap()


def auto_claim(job_id):
    with _AUTO_LOCK:
        if _AUTO["state"] == "pending" and (not job_id or job_id == _AUTO["id"]):
            _AUTO.update({"state": "login", "detail": "浏览器已接管，等待登录…", "updated_at": time.time()})
            _log(f"[自动] {_AUTO['id']} 已被插件接管")
            return True, _auto_snap()
        return False, _auto_snap()


def auto_update(job_id, state, detail="", steps=None, ok=None):
    with _AUTO_LOCK:
        if not job_id or job_id != _AUTO["id"] or _AUTO["state"] in AUTO_TERMINAL:
            return False
        if state not in ("login", "need_manual", "running", "done", "failed"):
            return False
        if state != _AUTO["state"]:
            _log(f"[自动] {_AUTO['id']} {_AUTO['state']} → {state} {str(detail)[:60]}")
        _AUTO["state"] = state
        _AUTO["detail"] = str(detail or "")
        if isinstance(steps, list):
            _AUTO["steps"] = [str(x) for x in steps][:40]
        if ok is not None:
            _AUTO["ok"] = bool(ok)
        elif state in AUTO_TERMINAL:
            _AUTO["ok"] = (state == "done")
        _AUTO["updated_at"] = time.time()
        return True


# ★ 增强版 AppleScript：寻找现有 watchlist Tab 并直接切为 active Tab！
_ENSURE_TAB_APPLESCRIPT = '''
on run argv
	set targetURL to item 1 of argv
	set matchStr to "%s"
	tell application "Google Chrome"
		if it is not running then return "not_running"
		repeat with w in windows
			set tabIndex to 1
			repeat with t in tabs of w
				if (URL of t) contains matchStr then
					set active tab index of w to tabIndex
					set index of w to 1
					return "activated_existing"
				end if
				set tabIndex to tabIndex + 1
			end repeat
		end repeat
		-- 如果没找到已有 watchlist tab，检查是否有其他 Firstrade tab
		repeat with w in windows
			set tabIndex to 1
			repeat with t in tabs of w
				if (URL of t) contains "invest.firstrade.com" then
					set URL of t to targetURL
					set active tab index of w to tabIndex
					set index of w to 1
					return "navigated_existing"
				end if
				set tabIndex to tabIndex + 1
			end repeat
		end repeat
		if (count of windows) is 0 then
			make new window
			set URL of active tab of window 1 to targetURL
		else
			tell window 1 to make new tab with properties {URL:targetURL}
		end if
		return "opened_new"
	end tell
end run
''' % WATCHLIST_URL_MATCH

_SCRIPT_PATH = [None]


def _ensure_script_file():
    if _SCRIPT_PATH[0] and os.path.exists(_SCRIPT_PATH[0]):
        return _SCRIPT_PATH[0]
    p = os.path.join(tempfile.gettempdir(), "ft_ensure_watchlist_tab_v8.applescript")
    try:
        with open(p, "w", encoding="utf-8") as f:
            f.write(_ENSURE_TAB_APPLESCRIPT)
        _SCRIPT_PATH[0] = p
        return p
    except Exception as e:
        _log(f"写入 AppleScript 失败: {e}")
        return None


def ensure_watchlist_tab():
    """在 macOS 下智能唤醒并激活 Watchlist Tab，解除浏览器节流"""
    if sys.platform != "darwin":
        return "unsupported_os"
    sp = _ensure_script_file()
    if not sp:
        return "script_error"
    try:
        p = subprocess.run(["osascript", sp, WATCHLIST_URL],
                           capture_output=True, text=True, timeout=20)
        out = (p.stdout or "").strip()
        err = (p.stderr or "").strip()
        if out == "not_running":
            subprocess.Popen(["open", "-a", "Google Chrome", WATCHLIST_URL])
            return "launched_chrome"
        return out or ("error: " + err if err else "unknown")
    except Exception as e:
        return "error: %s" % e


def load_sector_symbols():
    data = _load_json(SECTORS_ALL_PATH)
    out, seen, per_group = [], set(), {}
    for g in SECTOR_GROUPS_FOR_WATCHLIST:
        arr = data.get(g)
        if not isinstance(arr, list):
            per_group[g] = 0
            continue
        cnt = 0
        for raw in arr:
            sym = str(raw).strip().upper()
            if not sym:
                continue
            key = sym.replace(".", "").replace("-", "")
            if key in seen:
                continue
            seen.add(key)
            out.append(sym)
            cnt += 1
        per_group[g] = cnt
    return out, per_group


_DATE_IN_LINE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_SYM_CLEAN = re.compile(r"[^A-Z0-9.\-]")


def parse_earnings_release(path=None):
    path = path or EARNINGS_RELEASE_PATH
    out = {}
    if not os.path.exists(path):
        return out
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                m = _DATE_IN_LINE.search(line)
                if not m:
                    continue
                try:
                    d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                except ValueError:
                    continue
                parts = [p.strip() for p in line.split(":")]
                sym = _SYM_CLEAN.sub("", parts[0].upper())
                session = parts[1].upper() if len(parts) >= 2 else ""
                if not sym:
                    continue
                arr = out.setdefault(d, [])
                if not any(item[0] == sym for item in arr):
                    arr.append((sym, session))
    except Exception as e:
        _log(f"解析 {os.path.basename(path)} 失败: {e}")
    return out


def _target_dates(today, back=1, ahead=0):
    dates = {today}
    for i in range(1, max(0, ahead) + 1):
        dates.add(today + timedelta(days=i))
    got, cur, guard = 0, today, 0
    while got < max(0, back) and guard < 30:
        cur = cur - timedelta(days=1)
        guard += 1
        dates.add(cur)
        if cur.weekday() < 5:
            got += 1
    return dates


def load_earnings_symbols(back=1, ahead=0, fallback=False):
    """★ 默认 fallback=False：目标日期无数据就返回空清单（严格同步会据此清空目标分组）"""
    today = date.today()
    if not os.path.exists(EARNINGS_RELEASE_PATH):
        return {"status": "error", "source": "earnings_release", "file": EARNINGS_RELEASE_PATH,
                "file_exists": False, "symbols": [], "count": 0, "today": today.isoformat(),
                "message": f"财报日历文件不存在：{EARNINGS_RELEASE_PATH}（为防误删已拒绝同步）"}
    by_date = parse_earnings_release()
    targets = _target_dates(today, back, ahead)
    picked = {d: by_date[d] for d in sorted(targets) if d in by_date}
    used_fallback = False

    if not picked and fallback and by_date:
        past = sorted([d for d in by_date if d <= today], reverse=True)[:max(1, back + 1)]
        picked = {d: by_date[d] for d in sorted(past)}
        used_fallback = True

    symbols, seen, day_map = [], set(), {}
    for d in sorted(picked.keys()):
        day_syms = []
        for sym, session in picked[d]:
            if d < today and session != "AMC":
                continue
            if d == today and session != "BMO":
                continue
            k = sym.replace(".", "").replace("-", "")
            if k not in seen:
                seen.add(k)
                symbols.append(sym)
            day_syms.append(sym)
        if day_syms:
            day_map[d.isoformat()] = day_syms

    if day_map:
        frm = f"财报日历 {min(day_map)}~{max(day_map)}" + ("（回退到最近财报日）" if used_fallback else "")
    else:
        frm = f"财报日历 {today.isoformat()}（目标日期无数据，不回退）"
    return {
        "status": "ok", "source": "earnings_release",
        "file": EARNINGS_RELEASE_PATH, "file_exists": True,
        "from": frm, "today": today.isoformat(), "back": back, "ahead": ahead,
        "fallback": used_fallback, "empty": not symbols, "dates": day_map,
        "count": len(symbols), "symbols": symbols,
    }


def build_wl_source(src, back=1, ahead=0, fallback=False):
    s = (src or DEFAULT_WL_SOURCE).strip().lower()
    if s in ("earnings", "earnings_release", "er", "release"):
        return load_earnings_symbols(back=back, ahead=ahead, fallback=fallback)
    if s in ("sectors", "sectors_all", "sector"):
        if not ENABLE_SECTORS_SOURCE:
            return {"status": "disabled", "source": "sectors_all", "symbols": [], "count": 0,
                    "message": "Sectors_All 数据源已停用"}
        symbols, per_group = load_sector_symbols()
        return {"status": "ok", "source": "sectors_all", "file": SECTORS_ALL_PATH,
                "from": "Sectors_All.json", "groups": per_group,
                "count": len(symbols), "symbols": symbols}
    return {"status": "error", "message": f"未知数据源: {src}", "symbols": [], "count": 0}


def _slim_position(sym, rec, verbose=False):
    """持仓记录瘦身：白名单字段 + 去 raw / dayTrend / 逐条 updated_at"""
    out = {"symbol": sym}
    for k in POSITION_LEAN_FIELDS:
        if k == "symbol":
            continue
        v = rec.get(k)
        if v in (None, "", "--", {}, []):
            continue
        if isinstance(v, str):
            v = v.strip()
            if not v or v == "--" or len(v) > POSITION_MAX_VALUE_LEN:
                continue
        out[k] = v
    # 老格式兼容：顶层缺字段时，从残留的 raw 里补一次（补完照样不落 raw）
    raw = rec.get("raw")
    if isinstance(raw, dict):
        alias = {"quantity": "quantity", "totalCost": "cost", "averageCost": "avg_cost",
                 "marketValue": "market_value", "price": "last_price",
                 "changePercent": "day_change", "change": "day_change_amount",
                 "gainlossPercent": "gainloss", "gainloss": "gainloss_amount",
                 "allocationPercent": "allocation"}
        for rk, ak in alias.items():
            if ak in out:
                continue
            v = raw.get(rk)
            if isinstance(v, (int, float)):
                out[ak] = v
            elif isinstance(v, str):
                v = v.strip()
                if v and v != "--" and len(v) <= POSITION_MAX_VALUE_LEN:
                    out[ak] = v
        if verbose:
            clean = {k: v for k, v in raw.items()
                     if k not in POSITION_JUNK_KEYS
                     and isinstance(v, (str, int, float))
                     and len(str(v)) <= POSITION_MAX_VALUE_LEN}
            if clean:
                out["raw"] = clean
    return out


def _write_positions(data, verbose, mode):
    data["_meta"] = {
        "updated_at": time.time(),
        "updated_at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len([k for k in data.keys() if not str(k).startswith("_")]),
        "mode": mode,
        "schema": "full_v1" if verbose else "lean_v1",
    }
    # ★ backup=True → 每次写入前把上一期存成 firstrade_positions.json.bak
    _atomic_write(POSITIONS_JSON_PATH, data, backup=True)
    return data["_meta"]["count"]


def save_positions(incoming, overwrite=False, verbose=None):
    if not isinstance(incoming, dict):
        return 0, 0
    if not incoming and not overwrite:
        return 0, 0
    verbose = POSITION_VERBOSE_DEFAULT if verbose is None else bool(verbose)
    with _FILE_LOCK:
        data = {} if overwrite else _load_json(POSITIONS_JSON_PATH)

        # 合并模式下，顺手把历史胖记录洗一遍
        if data:
            for k in list(data.keys()):
                if str(k).startswith("_"):
                    continue
                if isinstance(data[k], dict):
                    data[k] = _slim_position(str(k).strip().upper(), data[k], verbose)
                else:
                    data.pop(k, None)

        old_total = len([k for k in data.keys() if not str(k).startswith("_")])
        n = 0
        for key, val in incoming.items():
            if not isinstance(val, dict):
                continue
            sym = str(key).strip().upper()
            if not sym:
                continue
            slim = _slim_position(sym, val, verbose)
            if len(slim) <= 1:          # 只有 symbol，没有任何有效字段
                continue
            if not overwrite and isinstance(data.get(sym), dict):
                merged = dict(data[sym])
                merged.update(slim)
                slim = merged
            data[sym] = slim
            n += 1

        if overwrite and old_total >= 10 and n < old_total * 0.4:
            _log(f"⚠ 覆盖写入的持仓数({n}) 远少于原有({old_total})，"
                 f"旧数据已备份到 {os.path.basename(POSITIONS_JSON_PATH)}.bak")

        total = _write_positions(data, verbose, "overwrite" if overwrite else "merge")
    return n, total


def compact_positions(verbose=False):
    """一次性给历史胖 firstrade_positions.json 瘦身（写入前自动 .bak）"""
    with _FILE_LOCK:
        before = _file_size(POSITIONS_JSON_PATH)
        data = _load_json(POSITIONS_JSON_PATH)
        if not data:
            return {"status": "skip", "reason": "empty",
                    "before": before, "after": before, "count": 0}
        out, shrunk = {}, 0
        for k, v in data.items():
            if str(k).startswith("_") or not isinstance(v, dict):
                continue
            sym = str(k).strip().upper()
            s = _slim_position(sym, v, verbose)
            if len(s) < len(v):
                shrunk += 1
            out[sym] = s
        cnt = _write_positions(out, verbose, "compact")
        after = _file_size(POSITIONS_JSON_PATH)
    return {"status": "ok", "count": cnt, "shrunk": shrunk,
            "before": before, "after": after,
            "saved_pct": round((1 - (after / before)) * 100, 1) if before else 0.0,
            "schema": "full_v1" if verbose else "lean_v1"}


def _status_code(rec):
    st = rec.get("st") or rec.get("status_code")
    if isinstance(st, str) and st.strip():
        c = st.strip()[:1].upper()
        if c in ("F", "C", "P", "X"):
            return c
    txt = "{} {} {}".format(rec.get("status", ""), rec.get("status_text", ""),
                            (rec.get("raw") or {}).get("statusCategory", "")
                            if isinstance(rec.get("raw"), dict) else "")
    if _ST_FILL.search(txt):
        return "F"
    if _ST_CANCEL.search(txt):
        return "C"
    if _ST_PEND.search(txt):
        return "P"
    return "X"


def _slim_order(rec, verbose=False):
    out = {}
    for k in ORDER_LEAN_FIELDS:
        if k == "st":
            out["st"] = _status_code(rec)
            continue
        v = rec.get(k)
        if k == "quantity" and v in (None, ""):
            v = rec.get("qty")
        if v in (None, "", {}, []):
            continue
        out[k] = v
    if verbose:
        for k in ORDER_EXTRA_FIELDS:
            v = rec.get(k)
            if v in (None, "", {}, []):
                continue
            out[k] = v
    return out


def _extract_orders(data):
    orders = data.get("orders")
    if isinstance(orders, dict):
        return dict(orders)
    return {k: v for k, v in data.items()
            if isinstance(v, dict) and not str(k).startswith("_")}


def _maybe_backup_fat(shrunk):
    if shrunk <= 0:
        return
    fat = ORDERS_JSON_PATH + ".fat.bak"
    if os.path.exists(fat) or not os.path.exists(ORDERS_JSON_PATH):
        return
    try:
        shutil.copy2(ORDERS_JSON_PATH, fat)
        _log(f"已将瘦身前的完整订单备份到 {fat}")
    except Exception as e:
        _log(f"备份完整订单失败: {e}")


def _write_orders(orders, verbose, shrunk):
    _maybe_backup_fat(shrunk)
    out = {
        "_meta": {
            "updated_at": time.time(),
            "updated_at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(orders), "mode": "append",
            "schema": "full_v1" if verbose else "lean_v1",
        },
        "orders": orders,
    }
    _atomic_write(ORDERS_JSON_PATH, out, backup=True)


def save_orders(incoming, verbose=None):
    if not isinstance(incoming, dict) or not incoming:
        return 0, 0, 0, 0
    verbose = ORDER_VERBOSE_DEFAULT if verbose is None else bool(verbose)
    with _ORDER_LOCK:
        data = _load_json(ORDERS_JSON_PATH)
        orders = _extract_orders(data)
        old_total = len(orders)
        added = updated = 0
        for key, val in incoming.items():
            if not isinstance(val, dict):
                continue
            k = str(key).strip()
            sym = str(val.get("symbol", "")).strip().upper()
            side = str(val.get("side", "")).strip().lower()
            d = str(val.get("date", "")).strip()
            if not k or not sym or side not in ("buy", "sell") or not d:
                continue
            rec = dict(val)
            rec["symbol"] = sym
            rec["side"] = side
            old = orders.get(k)
            if old:
                merged = dict(old)
                for kk, vv in rec.items():
                    if vv not in (None, "", {}, []):
                        merged[kk] = vv
                orders[k] = merged
                updated += 1
            else:
                orders[k] = rec
                added += 1
        slim, shrunk = {}, 0
        for k, v in orders.items():
            if not isinstance(v, dict):
                continue
            s = _slim_order(v, verbose)
            if len(s) < len(v):
                shrunk += 1
            slim[k] = s
        total = len(slim)
        if total < old_total:
            _log(f"⚠ 拒绝写入：合并后条数 {total} < 原有 {old_total}")
            return 0, 0, old_total, 0
        _write_orders(slim, verbose, shrunk)
    return added, updated, total, shrunk


def compact_orders(verbose=False):
    with _ORDER_LOCK:
        before = _file_size(ORDERS_JSON_PATH)
        data = _load_json(ORDERS_JSON_PATH)
        orders = _extract_orders(data)
        if not orders:
            return {"status": "skip", "reason": "empty", "before": before,
                    "after": before, "count": 0}
        slim, shrunk = {}, 0
        for k, v in orders.items():
            if not isinstance(v, dict):
                continue
            s = _slim_order(v, verbose)
            if len(s) < len(v):
                shrunk += 1
            slim[k] = s
        _write_orders(slim, verbose, shrunk)
        after = _file_size(ORDERS_JSON_PATH)
    return {
        "status": "ok", "count": len(slim), "shrunk": shrunk,
        "before": before, "after": after,
        "saved_pct": round((1 - (after / before)) * 100, 1) if before else 0.0,
        "schema": "full_v1" if verbose else "lean_v1",
    }

# ---------------------------------------------------------------------------
# ★ 账户记录页（/app/history）兜底写入：订单页为空时由插件调用
#   key 规则与 Firstrade_order.py 一致：90185542-10000 起递增
#   去重：同 symbol+side+date 的已有记录（非取消/待成交），数量相同或老记录无数量 → 视为同一笔
# ---------------------------------------------------------------------------
HIST_KEY_PREFIX = "90185542"
HIST_KEY_START = 10000


def _hist_key_num(key):
    m = re.fullmatch(HIST_KEY_PREFIX + r"-(\d+)", str(key))
    return int(m.group(1)) if m else None


def _same_qty(a, b):
    try:
        return abs(float(a) - float(b)) < 1e-6
    except (TypeError, ValueError):
        return False


def save_history_orders(records):
    if not isinstance(records, list) or not records:
        return {"added": 0, "skipped": 0, "invalid": 0, "total": 0}
    with _ORDER_LOCK:
        data = _load_json(ORDERS_JSON_PATH)
        orders = _extract_orders(data)
        nums = [n for n in (_hist_key_num(k) for k in orders) if n is not None and n >= HIST_KEY_START]
        next_num = (max(nums) if nums else HIST_KEY_START - 1) + 1

        pool = {}   # (symbol, side, date) -> [已有记录...]，匹配一次消耗一条
        for v in orders.values():
            if not isinstance(v, dict):
                continue
            if str(v.get("st") or "F").strip().upper()[:1] in ("C", "P"):
                continue
            fp = (str(v.get("symbol", "")).strip().upper(),
                  str(v.get("side", "")).strip().lower(),
                  str(v.get("date", "")).strip())
            pool.setdefault(fp, []).append(v)

        added = skipped = invalid = 0
        for rec in records:
            if not isinstance(rec, dict):
                invalid += 1
                continue
            sym = str(rec.get("symbol", "")).strip().upper()
            side = str(rec.get("side", "")).strip().lower()
            d = str(rec.get("date", "")).strip()
            qty = rec.get("quantity")
            if not sym or side not in ("buy", "sell") or not d or qty in (None, "", 0):
                invalid += 1
                continue
            cands = pool.get((sym, side, d), [])
            hit = next((i for i, o in enumerate(cands)
                        if o.get("quantity") in (None, "") or _same_qty(o.get("quantity"), qty)), None)
            if hit is not None:
                cands.pop(hit)
                skipped += 1
                continue
            key = f"{HIST_KEY_PREFIX}-{next_num}"
            next_num += 1
            new_rec = dict(rec)
            new_rec.update({"symbol": sym, "side": side, "date": d, "st": "F"})
            orders[key] = _slim_order(new_rec)
            added += 1
            _log(f"[账户记录] 新增 {key}: {orders[key]}")

        if added:
            _write_orders(orders, False, 0)
        total = len(orders)
    return {"added": added, "skipped": skipped, "invalid": invalid, "total": total,
            "bytes": _file_size(ORDERS_JSON_PATH)}

def save_watchlist(incoming, overwrite=True, group="", groups=None):
    """★ v11：Earning 系列行情；每条带 group + updated_at（供 G 键缓存判断新鲜度）；写前 .bak"""
    if not isinstance(incoming, dict):
        return 0, 0, "invalid"
    if not incoming and not overwrite:
        return 0, 0, "empty"
    group = _clean_group(group)
    with _WL_LOCK:
        data = _load_json(WATCHLIST_JSON_PATH)
        quotes = data.get("quotes") if isinstance(data.get("quotes"), dict) else {}
        meta_old = data.get("_meta") or {}
        mode = "overwrite" if overwrite else "merge"
        base = {} if overwrite else dict(quotes)
        now = time.time()
        n = 0
        touched = set()
        for key, val in incoming.items():
            if not isinstance(val, dict):
                continue
            sym = str(key).strip().upper()
            if not sym:
                continue
            rec = dict(val)
            rec["symbol"] = sym
            rec["group"] = _clean_group(rec.get("group") or group)
            rec["updated_at"] = now
            for k in [k for k in base if _sym_key(k) == _sym_key(sym)]:
                base.pop(k, None)
            base[sym] = rec
            touched.add(rec["group"])
            n += 1
        gmeta = {} if overwrite else dict(meta_old.get("groups") or {})
        if overwrite and isinstance(groups, list):
            touched |= {_clean_group(g) for g in groups if _clean_group(g)}
        for g in touched:
            if g:
                gmeta[g] = {"updated_at": now, "count": sum(1 for r in base.values() if r.get("group") == g)}
        out = {
            "_meta": {"updated_at": now, "updated_at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
                      "count": len(base), "mode": mode,
                      "group": group or meta_old.get("group", ""), "groups": gmeta},
            "quotes": base,
        }
        _atomic_write(WATCHLIST_JSON_PATH, out, backup=True)
    return n, len(base), mode

# ---------------------------------------------------------------------------
# 自选股分组归属  firstrade_wl_membership.json
#   { "_meta": {...}, "page_groups": [...],
#     "groups": { "买": {"symbols": [...], "count": n, "complete": true,
#                        "scanned_at": ts, "updated_at": ts, "source": "..."} },
#     "recent": [ {op, group, symbol/count, source, ts}, ... ] }
# ---------------------------------------------------------------------------
def _clean_group(g):
    return _GROUP_TAIL.sub("", str(g or "").replace("\u00a0", " ")).strip()


def _sym_key(s):
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def _clean_symbols(arr):
    out, seen = [], set()
    for s in arr or []:
        sym = str(s).strip().upper()
        k = _sym_key(sym)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(sym)
    return sorted(out)


def _mem_load():
    data = _load_json(WL_MEMBERSHIP_JSON_PATH)
    if not isinstance(data.get("groups"), dict):
        data["groups"] = {}
    if not isinstance(data.get("recent"), list):
        data["recent"] = []
    return data


def _mem_write(data, note):
    now = time.time()
    note = dict(note or {})
    note["ts"] = now
    data["recent"] = (data.get("recent") or [])[-(MEMBER_RECENT_MAX - 1):] + [note]
    data["_meta"] = {
        "updated_at": now,
        "updated_at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
        "groups": len(data["groups"]),
        "schema": "membership_v1",
    }
    _atomic_write(WL_MEMBERSHIP_JSON_PATH, data)


def save_membership_snapshot(group, symbols, complete=True, source="", page_groups=None):
    g = _clean_group(group)
    if not g:
        return {"status": "skip", "reason": "no group"}
    syms = _clean_symbols(symbols)
    source = str(source or "")
    with _MEM_LOCK:
        data = _mem_load()
        rec = dict(data["groups"].get(g) or {})
        old = _clean_symbols(rec.get("symbols") or [])
        now = time.time()
        mode = "snapshot" if complete else "merge"
        # 被动快照骤减 → 疑似页面未加载完，降级为合并
        if complete and source.startswith("passive") and len(old) >= 20 and len(syms) < len(old) * 0.3:
            mode, complete = "merge_guard", False
            _log(f"[归属] 「{g}」被动快照 {len(syms)} 远少于原有 {len(old)}，降级为合并")
        new = syms if complete else _clean_symbols(old + syms)
        old_k, new_k = set(map(_sym_key, old)), set(map(_sym_key, new))
        added = sorted(s for s in new if _sym_key(s) not in old_k)
        removed = sorted(s for s in old if _sym_key(s) not in new_k)
        if complete:
            rec["complete"] = True
            rec["scanned_at"] = now
        rec.setdefault("complete", False)
        rec.update({"symbols": new, "count": len(new), "source": source, "updated_at": now})
        data["groups"][g] = rec
        pg_changed = False
        if isinstance(page_groups, list) and page_groups:
            pg = [_clean_group(x) for x in page_groups if _clean_group(x)]
            if pg and pg != data.get("page_groups"):
                data["page_groups"] = pg
                pg_changed = True
            # ★ 只在「全量扫描」时清理（那时分组列表是刚读的），防止残留 Watch/买买买 等已删除分组
            if source == "scan_all" and len(pg) >= 2:
                keep = {x.lower() for x in pg} | {g.lower()}
                stale = [x for x in list(data["groups"].keys()) if _clean_group(x).lower() not in keep]
                for x in stale:
                    data["groups"].pop(x, None)
                if stale:
                    pg_changed = True
                    _log(f"[归属] 网页上已不存在的分组已从本机移除：{stale}")
        if added or removed or complete or pg_changed or "symbols" not in (data["groups"].get(g) or {}):
            _mem_write(data, {"op": mode, "group": g, "count": len(new), "source": source,
                              "added": added[:30], "removed": removed[:30]})
    if added or removed:
        _log(f"[归属] 「{g}」{mode} {len(new)} 只 (+{len(added)} -{len(removed)}) via {source}")
    return {"status": "ok", "group": g, "mode": mode, "count": len(new),
            "added": len(added), "removed": len(removed)}


def apply_membership_event(group, symbol, op, source=""):
    g = _clean_group(group)
    sym = str(symbol or "").strip().upper()
    k = _sym_key(sym)
    if not g or not k or op not in ("add", "remove"):
        return {"status": "skip"}
    with _MEM_LOCK:
        data = _mem_load()
        rec = dict(data["groups"].get(g) or {"symbols": [], "complete": False})
        syms = [s for s in (rec.get("symbols") or []) if _sym_key(s) != k]
        if op == "add":
            syms.append(sym)
        syms = _clean_symbols(syms)
        rec.update({"symbols": syms, "count": len(syms), "source": source, "updated_at": time.time()})
        rec.setdefault("complete", False)
        data["groups"][g] = rec
        _mem_write(data, {"op": op, "group": g, "symbol": sym, "source": source})
    _log(f"[归属] {op} {sym} @「{g}」 via {source}")
    return {"status": "ok", "group": g, "symbol": sym, "op": op, "count": len(syms)}


# ---------------------------------------------------------------------------
# ★ G 键实时取数：保存结果 / 单只 patch 持仓 / 决定取数路径
# ---------------------------------------------------------------------------
def save_live_quotes(batch, group="", source=""):
    """★ 批量保存 G 键取数结果（同组/同页的其它股票一起缓存）"""
    if not isinstance(batch, dict) or not batch:
        return 0
    now = time.time()
    n = 0
    with _LIVE_LOCK:
        data = _load_json(LIVE_QUOTES_JSON_PATH)
        quotes = data.get("quotes") if isinstance(data.get("quotes"), dict) else {}
        for key, d in batch.items():
            if not isinstance(d, dict):
                continue
            sym = str(d.get("symbol") or key or "").strip().upper()
            if not sym:
                continue
            rec = {"symbol": sym, "updated_at": now}
            for k in ("change_pct", "change_pct_num", "last"):
                v = d.get(k)
                if v not in (None, ""):
                    rec[k] = v
            if "%" not in str(rec.get("change_pct", "")):
                continue
            rec["source"] = d.get("source") or source
            g = _clean_group(d.get("group") or group)
            if g:
                rec["group"] = g
            for k in [k for k in quotes if _sym_key(k) == _sym_key(sym)]:
                quotes.pop(k, None)
            quotes[sym] = rec
            n += 1
        if not n:
            return 0
        cutoff = now - LIVE_QUOTES_MAX_AGE_H * 3600
        quotes = {k: v for k, v in quotes.items()
                  if isinstance(v, dict) and float(v.get("updated_at") or 0) >= cutoff}
        if len(quotes) > LIVE_QUOTES_MAX:
            keep = sorted(quotes.items(), key=lambda kv: float((kv[1] or {}).get("updated_at") or 0),
                          reverse=True)[:LIVE_QUOTES_MAX]
            quotes = dict(keep)
        _atomic_write(LIVE_QUOTES_JSON_PATH, {
            "_meta": {"updated_at": now, "updated_at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
                      "count": len(quotes)},
            "quotes": quotes})
    _log(f"[取数] 缓存 {n} 只行情 via {source or '?'} {group or ''}")
    return n


def save_live_quote(symbol, d):
    if not isinstance(d, dict):
        return False
    return save_live_quotes({str(symbol).upper(): d}, d.get("group", ""), d.get("source", "")) > 0


def patch_positions(records):
    """★ 批量更新持仓字段（打 patched_at 统一时间）；不动 _meta.updated_at、不覆盖 .bak"""
    if not isinstance(records, dict) or not records:
        return 0
    now = time.time()
    with _FILE_LOCK:
        data = _load_json(POSITIONS_JSON_PATH)
        if not data:
            return 0
        idx = {_sym_key(k): k for k in data if not str(k).startswith("_")}
        n = 0
        for sym, rec in records.items():
            key = idx.get(_sym_key(sym))
            if not key or not isinstance(rec, dict):
                continue
            slim = _slim_position(key, rec)
            if len(slim) <= 1:
                continue
            merged = dict(data[key]) if isinstance(data[key], dict) else {}
            merged.update(slim)
            merged["patched_at"] = now
            data[key] = merged
            n += 1
        if n:
            meta = data.get("_meta") if isinstance(data.get("_meta"), dict) else {}
            meta["patched_at"] = now
            meta["patched_count"] = n
            data["_meta"] = meta
            _atomic_write(POSITIONS_JSON_PATH, data)
    return n


def patch_position(symbol, rec):
    return patch_positions({symbol: rec}) > 0


def fresh_quote(symbol, max_age):
    """★ G 键缓存：持仓 / 实时取数 / Earning 快照 里，取 max_age 秒内最新的一条"""
    if max_age <= 0:
        return None
    now = time.time()
    k = _sym_key(symbol)
    best = [None]

    def consider(t, src, grp, chg, last):
        try:
            t = float(t or 0)
        except (TypeError, ValueError):
            t = 0
        if not t or not chg or "%" not in str(chg) or now - t > max_age:
            return
        if best[0] is None or t > best[0]["ts"]:
            best[0] = {"ts": t, "source": src, "group": grp or "", "change_pct": chg, "last": last or ""}

    pos = _load_json(POSITIONS_JSON_PATH)
    pmeta = pos.get("_meta") or {}
    for key, rec in pos.items():
        if str(key).startswith("_") or not isinstance(rec, dict) or _sym_key(key) != k:
            continue
        t = float(rec.get("patched_at") or 0)
        if pmeta.get("mode") == "overwrite":
            t = max(t, float(pmeta.get("updated_at") or 0))
        consider(t, "positions", "", rec.get("day_change"), rec.get("last_price"))
    for path, src in ((LIVE_QUOTES_JSON_PATH, "live"), (WATCHLIST_JSON_PATH, "earning")):
        d = _load_json(path)
        q = d.get("quotes") if isinstance(d.get("quotes"), dict) else {}
        mt = (d.get("_meta") or {}).get("updated_at")
        for key, rec in q.items():
            if not isinstance(rec, dict) or _sym_key(key) != k:
                continue
            consider(rec.get("updated_at") or mt, rec.get("source") or src, rec.get("group", ""),
                     rec.get("change_pct"), rec.get("last"))
    return best[0]


def drop_membership_group(group):
    g = _clean_group(group)
    if not g:
        return {"status": "skip"}
    with _MEM_LOCK:
        data = _mem_load()
        existed = data["groups"].pop(g, None) is not None
        pg = data.get("page_groups")
        changed = False
        if isinstance(pg, list):
            npg = [x for x in pg if _clean_group(x) != g]
            changed = len(npg) != len(pg)
            data["page_groups"] = npg
        if existed or changed:
            _mem_write(data, {"op": "drop_group", "group": g})
    _log(f"[归属] 分组「{g}」已删除，移除本机记录")
    return {"status": "ok", "group": g, "dropped": existed}


_EARNING_GROUP_RE = re.compile(r"^EARNING\d*$", re.I)


def _is_earning_group(g):
    return bool(_EARNING_GROUP_RE.match(re.sub(r"\s+", "", _clean_group(g))))


def _is_held(rec):
    """数量不为 0 才算持仓；没有数量字段时按持仓处理"""
    if not isinstance(rec, dict):
        return False
    raw = str(rec.get("quantity", "")).replace(",", "").strip()
    try:
        return float(raw) != 0
    except ValueError:
        return True


def build_quote_plan(symbol):
    """持仓页 → 所在 Earning 系列分组（成员少的优先，最多 2 个）。两者都没有 → 空列表（调用方走 Z）"""
    k = _sym_key(symbol)
    plan = []
    pos = _load_json(POSITIONS_JSON_PATH)
    if any(_sym_key(s) == k and _is_held(r) for s, r in pos.items() if not str(s).startswith("_")):
        plan.append({"src": "positions"})

    mem = _load_json(WL_MEMBERSHIP_JSON_PATH)
    groups = mem.get("groups") if isinstance(mem.get("groups"), dict) else {}
    hits = []
    for g, r in groups.items():
        if not isinstance(r, dict) or not _is_earning_group(g):
            continue
        if any(_sym_key(s) == k for s in (r.get("symbols") or [])):
            hits.append((int(r.get("count") or 0), _clean_group(g)))
    names = [g for _, g in sorted(hits)[:2]]

    if not names:      # 归属数据没扫过时，用 Earning 行情快照兜底
        snap = _load_json(WATCHLIST_JSON_PATH).get("quotes")
        if isinstance(snap, dict):
            for key, rec in snap.items():
                if _sym_key(key) == k and isinstance(rec, dict) and _is_earning_group(rec.get("group") or "Earning"):
                    names.append(_clean_group(rec.get("group") or "Earning"))
                    break
    plan += [{"src": "group", "group": g} for g in names]
    return plan

def launch_chart(symbol):
    try:
        try:
            import pyperclip
            pyperclip.copy(symbol)
        except Exception:
            pass
        subprocess.Popen([PYTHON_EXEC, STOCK_CHART_PY, symbol], start_new_session=True)
        return True, None
    except Exception as e:
        return False, str(e)


def _qint(qs, key, default):
    try:
        return int(qs.get(key, [default])[0])
    except Exception:
        return default


class StockRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def _reply(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _origin_ok(self):
        """浏览器网页发起的跨域请求一定带 Origin；只放行本机脚本(无 Origin)和插件(chrome-extension://)"""
        o = self.headers.get("Origin")
        return (not o) or o.startswith("chrome-extension://")

    def _handle_symbol_task(self, action):
        """/wl_add 与 /wl_remove 共用：激活 watchlist Tab → 排队（同 symbol+分组去重）→ 可选阻塞等待结果"""
        try:
            body = self._read_json_body()
            symbol = str(body.get("symbol", "")).strip().upper()
            group = str(body.get("group", "")).strip()
            wait = float(body.get("wait", 0) or 0)
            restore = bool(body.get("restore", True))
            if not symbol:
                self._reply(400, {"status": "error", "ok": False, "message": "no symbol"})
                return
            if action == "remove" and not group:
                self._reply(400, {"status": "error", "ok": False, "message": "删除必须指定分组"})
                return
            activate = bool(body.get("activate", True))
            # ★ activate=False：持仓页排队移出等场景，绝不跑 AppleScript（它可能把当前页跳转走）
            tab = ensure_watchlist_tab() if activate else "skipped"
            _log(f"[任务] 激活 Watchlist 页面 -> {tab}")
            t = find_active_task(action, symbol, group)
            if t:
                _log(f"[任务] 复用已排队的 {action} {symbol}@{group} id={t['id']}")
            else:
                extra = {"restore": restore}
                if not activate:
                    extra["ttl"] = 3600          # 等用户打开 watchlist 页，最多保留 1 小时
                t = new_task(action, symbol, group, extra)
                _log(f"[任务] 排队 {action} {symbol} {'→' if action == 'add' else '✕'} 「{group or '当前分组'}」 id={t['id']}")
            if wait > 0:
                t["event"].wait(min(wait, 180))
            res = t.get("result")
            if res:
                out = {"status": "ok", "id": t["id"], "tab": tab, "action": action}
                out.update(res)
                self._reply(200, out)
            else:
                self._reply(200, {
                    "status": "pending", "id": t["id"], "tab": tab, "ok": False, "action": action,
                    "message": "任务已排队、页面已激活，但未在等待时间内完成（检查 watchlist 页面是否登录/网络是否通畅）"})
        except Exception as e:
            _log(f"/wl_{action} 失败: {e}")
            self._reply(500, {"status": "error", "ok": False, "message": str(e)})

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        path = urlparse(self.path).path
        if not self._origin_ok():
            self._reply(403, {"status": "error", "message": "forbidden origin"}); return

        if path == "/sync_positions":
            try:
                body = self._read_json_body()
                incoming = body.get("positions", body) if isinstance(body.get("positions"), dict) else body
                overwrite = bool(body.get("overwrite", False))
                n, total = save_positions(incoming, overwrite=overwrite)
                self._reply(200, {"status": "ok", "saved": n, "total": total, "overwrite": overwrite})
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return

        if path == "/sync_orders":
            try:
                body = self._read_json_body()
                incoming = body.get("orders") if isinstance(body.get("orders"), dict) else body
                verbose = body.get("verbose", None)
                added, updated, total, shrunk = save_orders(incoming, verbose=verbose)
                self._reply(200, {"status": "ok", "added": added, "updated": updated,
                                  "total": total, "shrunk": shrunk,
                                  "bytes": _file_size(ORDERS_JSON_PATH)})
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return

        if path == "/compact_orders":
            try:
                body = self._read_json_body()
                r = compact_orders(bool(body.get("verbose", False)))
                self._reply(200, r)
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return

        if path == "/sync_history_orders":
            try:
                body = self._read_json_body()
                r = save_history_orders(body.get("records"))
                out = {"status": "ok"}
                out.update(r)
                self._reply(200, out)
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return

        if path == "/compact_positions":
            try:
                body = self._read_json_body()
                self._reply(200, compact_positions(bool(body.get("verbose", False))))
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return

        if path == "/sync_watchlist":
            try:
                body = self._read_json_body()
                incoming = body.get("quotes") if isinstance(body.get("quotes"), dict) else body
                overwrite = bool(body.get("overwrite", True))
                n, total, mode = save_watchlist(incoming, overwrite=overwrite, group=str(body.get("group", "")),
                                                groups=body.get("groups") if isinstance(body.get("groups"), list) else None)
                self._reply(200, {"status": "ok", "saved": n, "total": total, "mode": mode})
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return

        if path in ("/wl_add", "/wl_remove"):
            self._handle_symbol_task("add" if path == "/wl_add" else "remove")
            return

        if path == "/wl_membership":
            try:
                body = self._read_json_body()
                if body.get("drop"):
                    self._reply(200, drop_membership_group(body.get("group")))
                    return
                r = save_membership_snapshot(body.get("group"), body.get("symbols") or [],
                                             complete=bool(body.get("complete", True)),
                                             source=str(body.get("source", "")),
                                             page_groups=body.get("page_groups"))
                self._reply(200, r)
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return

        if path == "/wl_membership_event":
            try:
                body = self._read_json_body()
                r = apply_membership_event(body.get("group"), body.get("symbol"),
                                           str(body.get("op", "")), str(body.get("source", "")))
                self._reply(200, r)
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return

        # ★ 全量扫描所有分组的归属（图表 M 键 / 其它脚本）
        if path == "/wl_scan_groups":
            try:
                body = self._read_json_body()
                groups = body.get("groups")
                groups = [str(x).strip() for x in groups if str(x).strip()] if isinstance(groups, list) else None
                wait = float(body.get("wait", 0) or 0)
                tab = ensure_watchlist_tab()
                t = find_active_task("scan_groups")
                if t:
                    _log(f"[任务] 已有扫描任务 {t['id']} 在进行，复用")
                else:
                    t = new_task("scan_groups", "", "", {"groups": groups, "restore": True,
                                                         "lease": 900, "ttl": 1500})
                    _log(f"[任务] 排队 scan_groups {groups or '(页面全部分组)'} id={t['id']}")
                if wait > 0:
                    t["event"].wait(min(wait, 900))
                res = t.get("result")
                if res:
                    out = {"status": "ok", "id": t["id"], "tab": tab}
                    out.update(res)
                    self._reply(200, out)
                else:
                    self._reply(200, {"status": "pending", "id": t["id"], "tab": tab, "ok": False,
                                      "message": "扫描任务已排队但未在等待时间内完成（稍后图表会自动刷新）"})
            except Exception as e:
                self._reply(500, {"status": "error", "ok": False, "message": str(e)})
            return

        if path == "/wl_task_result":
            try:
                body = self._read_json_body()
                tid = str(body.get("id"))
                reported_ok = bool(body.get("ok"))
                with _TASK_LOCK:
                    t = _TASKS.get(tid)
                    info = (t.get("action"), t.get("symbol"), t.get("group")) if t else (None, None, None)
                # ★ 先记账（F 键添加成功 / 已存在 都说明该 symbol 在该分组），再唤醒等待方
                if reported_ok and info[0] == "add":
                    d = body.get("data") or {}
                    grp = d.get("group") or info[2]
                    sym = d.get("symbol") or info[1]
                    if grp and sym:
                        try:
                            apply_membership_event(grp, sym, "add", "agent_add")
                        except Exception as e:
                            _log(f"[归属] 记账失败: {e}")
                if reported_ok and info[0] == "remove":
                    d = body.get("data") or {}
                    grp = d.get("group") or info[2]
                    sym = d.get("symbol") or info[1]
                    if grp and sym:
                        try:
                            apply_membership_event(grp, sym, "remove", "agent_remove")
                        except Exception as e:
                            _log(f"[归属] 删除记账失败: {e}")
                if reported_ok and info[0] == "quote":
                    d = body.get("data") or {}
                    sym = str(d.get("symbol") or info[1] or "").upper()
                    if sym:
                        try:
                            batch = dict(d.get("batch") or {}) if isinstance(d.get("batch"), dict) else {}
                            batch.setdefault(sym, d)
                            save_live_quotes(batch, d.get("group", ""), d.get("source", ""))
                            if isinstance(d.get("positions"), dict) and d["positions"]:
                                n = patch_positions(d["positions"])
                                _log(f"[取数] 持仓页 {n} 只已整批刷新")
                            elif d.get("source") == "positions" and isinstance(d.get("record"), dict):
                                patch_positions({sym: d["record"]})
                        except Exception as e:
                            _log(f"[取数] 保存失败: {e}")
                ok = finish_task(tid, reported_ok, str(body.get("message", "")), body.get("data"))
                _log(f"[任务] 回报 id={tid} ok={reported_ok} msg={str(body.get('message',''))[:90]}")
                self._reply(200, {"status": "ok" if ok else "unknown_task"})
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return

        # ★ G 键：持仓/Earning 先查缓存，过期才让浏览器抓；两者都不是 → 返回 fallback，由客户端走 Z
        if path == "/ft_quote":
            try:
                body = self._read_json_body()
                symbol = str(body.get("symbol", "")).strip().upper()
                if not symbol:
                    self._reply(400, {"status": "error", "ok": False, "message": "no symbol"})
                    return
                plan = build_quote_plan(symbol)
                if not plan:
                    _log(f"[取数] {symbol} 既非持仓也非 Earning → 不走浏览器，交给客户端 Z")
                    self._reply(200, {"status": "no_source", "ok": False, "fallback": "futu",
                                      "action": "quote", "id": "",
                                      "message": f"{symbol} 既非持仓也非 Earning 系列分组，请改用 Z（Futu）"})
                    return
                wait = float(body.get("wait", 0) or 0)
                force = bool(body.get("force", False))
                try:
                    max_age = float(body.get("max_age_min", QUOTE_FRESH_MIN)) * 60
                except (TypeError, ValueError):
                    max_age = QUOTE_FRESH_MIN * 60
                if not force:
                    hit = fresh_quote(symbol, max_age)
                    if hit:
                        age = max(0, int((time.time() - hit["ts"]) / 60))
                        lab = _QUOTE_SRC_LABEL.get(hit["source"], hit["source"]) + (f"「{hit['group']}」" if hit["group"] else "")
                        msg = (f"{symbol} 变更% {hit['change_pct']}｜现价 {hit['last'] or '--'}"
                               f"（缓存 {age} 分钟前·{lab}，⇧G 强制刷新）")
                        _log(f"[取数] {symbol} 命中缓存 {age}min via {lab}")
                        self._reply(200, {"status": "ok", "ok": True, "cached": True, "action": "quote", "id": "",
                                          "message": msg, "data": {"symbol": symbol, "source": hit["source"],
                                                                   "group": hit["group"], "change_pct": hit["change_pct"],
                                                                   "last": hit["last"], "age_min": age}})
                        return
                agent_ok = _LAST_AGENT_VISIBLE[0] and (time.time() - _LAST_AGENT_POLL[0]) < AGENT_ALIVE_SEC
                tab = "agent_visible" if agent_ok else ensure_watchlist_tab()
                t = find_active_task("quote", symbol)
                if t:
                    _log(f"[取数] {symbol} 已有任务 {t['id']}，复用")
                else:
                    t = new_task("quote", symbol, "", {"params": {"plan": plan}, "restore": True,
                                                       "lease": 240, "ttl": 900, "pending_ttl": 120})
                    _log(f"[取数] 排队 {symbol} plan={[p.get('group') or p['src'] for p in plan]} id={t['id']}")
                if wait > 0:
                    t["event"].wait(min(wait, 240))
                res = t.get("result")
                if res:
                    out = {"status": "ok", "id": t["id"], "tab": tab, "action": "quote", "plan": plan}
                    out.update(res)
                    self._reply(200, out)
                else:
                    self._reply(200, {"status": "pending", "id": t["id"], "tab": tab, "ok": False, "action": "quote",
                                      "plan": plan, "message": "取数任务已排队但未在等待时间内完成（检查 watchlist 页是否打开/登录）"})
            except Exception as e:
                self._reply(500, {"status": "error", "ok": False, "message": str(e)})
            return
        
        # ★ 远程快速交易（Python → 浏览器 ft_trade.js），at-most-once
        if path == "/wl_trade":
            try:
                body = self._read_json_body()
                symbol = str(body.get("symbol", "")).strip().upper()
                side = str(body.get("side", "")).strip().lower()
                if not symbol or side not in ("buy", "sell"):
                    self._reply(400, {"status": "error", "ok": False, "message": "需要 symbol 和 side=buy/sell"})
                    return
                params = {"side": side, "remove": bool(body.get("remove", True)), "dry": bool(body.get("dry", False))}

                def _int_qty(v):
                    try:
                        f = float(str(v).replace(",", "").strip())
                    except ValueError:
                        return None
                    return int(round(f)) if f > 0 and abs(f - round(f)) < 1e-9 else None

                if side == "buy":
                    qraw = str(body.get("qty", "") or "").strip()
                    if qraw and qraw.lower() != "all":
                        q = _int_qty(qraw)
                        if not q:
                            self._reply(400, {"status": "error", "ok": False, "message": "买入股数必须为正整数"})
                            return
                        params["qty"] = str(q)
                    else:
                        amount = float(body.get("amount") or 0)
                        if amount <= 0:
                            self._reply(400, {"status": "error", "ok": False, "message": "买入金额必须 > 0（浏览器会按网页现价换算股数）"})
                            return
                        params["amount"] = amount
                else:
                    qty = str(body.get("qty", "all")).replace(",", "").strip() or "all"
                    if qty.lower() != "all":
                        q = _int_qty(qty)
                        if not q:
                            self._reply(400, {"status": "error", "ok": False,
                                              "message": "卖出股数必须为正整数（网页端不支持碎股，碎股请用手机 App）"})
                            return
                        qty = str(q)
                    params["qty"] = qty
                wait = float(body.get("wait", 0) or 0)
                tab = ensure_watchlist_tab()
                t = find_active_task("trade", symbol)
                if t:
                    _log(f"[交易] {symbol} 已有进行中的交易任务 {t['id']}，复用（防重复下单）")
                else:
                    t = new_task("trade", symbol, "", {"params": params, "restore": True,
                                                       "lease": 900, "ttl": 1800, "pending_ttl": 120})
                    _log(f"[交易] 排队 {side} {symbol} {params} id={t['id']}")
                if wait > 0:
                    t["event"].wait(min(wait, 600))
                res = t.get("result")
                if res:
                    out = {"status": "ok", "id": t["id"], "tab": tab, "action": "trade"}
                    out.update(res)
                    self._reply(200, out)
                else:
                    self._reply(200, {"status": "pending", "id": t["id"], "tab": tab, "ok": False,
                                      "message": "交易任务已排队但未在等待时间内完成（请勿重复提交，去订单页核对）"})
            except Exception as e:
                self._reply(500, {"status": "error", "ok": False, "message": str(e)})
            return

        if path == "/trade_log":
            try:
                body = self._read_json_body()
                body["logged_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                append_trade_log(body)
                _log(f"[交易日志] {body.get('mode')} {body.get('side')} {body.get('symbol')} "
                     f"status={body.get('status')} ok={body.get('ok')} 订单号={body.get('orderNo') or '-'}")
                self._reply(200, {"status": "ok"})
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return
        
        if path in ("/auto_run", "/auto_claim", "/auto_state"):
            if not self._origin_ok():
                self._reply(403, {"status": "error", "message": "forbidden origin"})
                return
            try:
                body = self._read_json_body()
                if path == "/auto_run":
                    created, job = auto_new(bool(body.get("force", False)))
                    self._reply(200, {"status": "ok" if created else "busy", "job": job})
                elif path == "/auto_claim":
                    claimed, job = auto_claim(str(body.get("id", "")))
                    self._reply(200, {"status": "ok", "claimed": claimed, "job": job})
                else:
                    ok = auto_update(str(body.get("id", "")), str(body.get("state", "")),
                                     body.get("detail", ""), body.get("steps"), body.get("ok"))
                    self._reply(200, {"status": "ok" if ok else "ignored"})
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return
        
        if path == "/plot":
            try:
                payload = self._read_json_body()
                symbol = str(payload.get("symbol", "")).strip().upper()
                positions = payload.get("positions") or {}
                saved, total = (0, 0)
                if positions:
                    saved, total = save_positions(positions)
                if not symbol:
                    self._reply(400, {"status": "error", "message": "no symbol"})
                    return
                ok, err = launch_chart(symbol)
                if ok:
                    self._reply(200, {"status": "ok", "symbol": symbol, "saved": saved, "total": total})
                else:
                    self._reply(500, {"status": "error", "message": err})
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return

        self._reply(404, {"status": "error", "message": "not found"})

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/ping":
            self._reply(200, {
                "status": "ok", "port": PORT, "python": PYTHON_EXEC,
                "chart_script_exists": os.path.exists(STOCK_CHART_PY),
                "wl_groups": WATCHLIST_GROUPS,
                "membership_exists": os.path.exists(WL_MEMBERSHIP_JSON_PATH),
                "membership_bytes": _file_size(WL_MEMBERSHIP_JSON_PATH),
                "wl_tasks_pending": pending_count(),
                "quote_fresh_min": QUOTE_FRESH_MIN,
                "auto_api": True,
                "orders_bytes": _file_size(ORDERS_JSON_PATH),
                "orders_schema_default": "full_v1" if ORDER_VERBOSE_DEFAULT else "lean_v1",
                "earnings_release": EARNINGS_RELEASE_PATH,
                "earnings_release_exists": os.path.exists(EARNINGS_RELEASE_PATH),
                "sectors_source_enabled": ENABLE_SECTORS_SOURCE,
                "watchlist_file": WATCHLIST_JSON_PATH,
                "trade_log": TRADE_LOG_PATH,
                "positions_bytes": _file_size(POSITIONS_JSON_PATH),
                "positions_bak_exists": os.path.exists(POSITIONS_JSON_PATH + ".bak"),
                "agent_last_poll_ago": (round(time.time() - _LAST_AGENT_POLL[0], 1)
                                        if _LAST_AGENT_POLL[0] else None),
            })
            return

        if path == "/auto_status":
            with _AUTO_LOCK:
                snap = _auto_snap()
            snap["age"] = round(time.time() - snap["updated_at"], 1) if snap["updated_at"] else None
            self._reply(200, snap)
            return
        
        if path == "/wl_groups":
            self._reply(200, {"status": "ok", "groups": WATCHLIST_GROUPS, "url": WATCHLIST_URL})
            return

        if path == "/wl_tasks":
            _LAST_AGENT_POLL[0] = time.time()
            _LAST_AGENT_VISIBLE[0] = qs.get("vis", ["0"])[0] == "1"
            tasks = take_tasks(_qint(qs, "max", 3))
            self._reply(200, {"status": "ok", "tasks": tasks, "server_time": time.time()})
            return

        if path == "/wl_task":
            tid = qs.get("id", [""])[0]
            with _TASK_LOCK:
                t = _TASKS.get(tid)
                pub = _task_public(t) if t else None
            self._reply(200, pub or {"status": "error", "message": "unknown task"})
            return

        if path == "/wl_source":
            try:
                src = (qs.get("src", [DEFAULT_WL_SOURCE])[0] or DEFAULT_WL_SOURCE)
                fb = qs.get("fallback", ["0"])[0] == "1"
                self._reply(200, build_wl_source(src, back=_qint(qs, "back", 1),
                                                 ahead=_qint(qs, "ahead", 0), fallback=fb))
            except Exception as e:
                self._reply(500, {"status": "error", "message": str(e)})
            return

        if path == "/positions":
            self._reply(200, _load_json(POSITIONS_JSON_PATH))
            return

        if path == "/orders":
            self._reply(200, _load_json(ORDERS_JSON_PATH))
            return

        if path == "/wl_membership":
            self._reply(200, _load_json(WL_MEMBERSHIP_JSON_PATH))
            return
        
        if path == "/quotes_live":
            self._reply(200, _load_json(LIVE_QUOTES_JSON_PATH))
            return
        
        if path == "/watchlist":
            self._reply(200, _load_json(WATCHLIST_JSON_PATH))
            return

        if path == "/trade_log":
            n = max(1, min(500, _qint(qs, "n", 50)))
            lines = []
            if os.path.exists(TRADE_LOG_PATH):
                with open(TRADE_LOG_PATH, "r", encoding="utf-8") as f:
                    lines = f.readlines()[-n:]
            out = []
            for ln in lines:
                try:
                    out.append(json.loads(ln))
                except Exception:
                    pass
            self._reply(200, {"status": "ok", "items": out})
            return

        self._reply(404, {"status": "error", "message": "not found"})

    def log_message(self, fmt, *args):
        try:
            line = fmt % args
        except Exception:
            line = str(fmt)
        if "/wl_tasks" in line:
            return
        sys.stderr.write(f"[BridgeServer] {line}\n")


if __name__ == "__main__":
    _er = load_earnings_symbols()
    print("=" * 72)
    print(f"  Firstrade 本地桥接服务已启动: http://127.0.0.1:{PORT}")
    print(f"  远程添加支持全自动寻找与切换标签页")
    print("=" * 72, flush=True)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), StockRequestHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")
        server.server_close()