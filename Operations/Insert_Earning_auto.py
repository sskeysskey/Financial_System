import sys
import json
import sqlite3
import subprocess
import os
import re
import math
import tempfile
from contextlib import closing
from datetime import date, datetime, timedelta
from functools import partial, lru_cache
from collections import OrderedDict

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget,
    QVBoxLayout, QHBoxLayout, QGroupBox, QTableWidget, QTableWidgetItem,
    QPushButton, QMessageBox, QLabel,
    QMenu, QGraphicsDropShadowEffect
)
from PyQt6.QtGui import QCursor, QKeySequence, QFont, QBrush, QColor, QShortcut, QAction
from PyQt6.QtCore import Qt, QTimer

try:
    from zoneinfo import ZoneInfo
    US_EASTERN = ZoneInfo("America/New_York")
except Exception:
    US_EASTERN = None

# --- 路径处理 ---
HOME = os.path.expanduser("~")
sys.path.append(os.path.join(HOME, 'Coding/Financial_System/Query'))
from Chart_input import plot_financial_data

TXT_PATH = os.path.join(HOME, "Coding/News/Earnings_Release_new.txt")
SECTORS_JSON_PATH = os.path.join(HOME, "Coding/Financial_System/Modules/Sectors_All.json")
DB_PATH = os.path.join(HOME, "Coding/Database/Finance.db")
DESCRIPTION_PATH = os.path.join(HOME, 'Coding/Financial_System/Modules/description.json')
COMPARE_DATA_PATH = os.path.join(HOME, 'Coding/News/backup/Compare_All.txt')
PANEL_CONFIG_PATH = os.path.join(HOME, 'Coding/Financial_System/Modules/Sectors_panel.json')
# Polymarket 预测数据路径
POLYMARKET_TXT_PATH = os.path.join(HOME, "Coding/News/earning_polymarket.txt")
# Firstrade 盘前/盘后涨跌数据路径
FIRSTRADE_JSON_PATH = os.path.join(HOME, "Coding/Financial_System/Modules/firstrade_watchlist_earning.json")
LIVE_QUOTES_PATH = os.path.join(HOME, "Coding/Financial_System/Modules/firstrade_quotes_live.json")

POSITIONS_PATH = os.path.join(HOME, "Coding/Financial_System/Modules/firstrade_positions.json")
HELD_GLOW_COLOR = QColor(255, 215, 0)   # 金色光晕

PERIOD_DISPLAY = {"BMO": "↩︎", "AMC": "↪︎", "TNS": "？"}
PERIOD_CN_MAP = {"BMO": "前", "AMC": "后", "TNS": "未"}  # 用于标题显示的中文映射
WEEKDAY_CN = "一二三四五六日"

# --- 列索引常量（避免加列后硬编码索引错位） ---
COL_SYMBOL = 0
COL_PRED = 1

# table2（前一交易日之前的交易日，已发布）—— 无盘前/盘后列
T2_COL_OLD = 2
T2_COL_NEW = 3
T2_COL_OP = 4
T2_HEADERS = ["Symbol", "预测", "旧百分比%", "新百分比%", "操作", "———————————————"]

# table1（上一交易日）—— 盘后列
T1_COL_POST = 2
T1_COL_PCT = 3
T1_COL_OP = 4
T1_HEADERS = ["Symbol", "预测", "盘后", "百分比(%)", "操作", "——————————————————————"]

# table_today（今天）—— 盘前列
T0_COL_PRE = 2
T0_HEADERS = ["Symbol", "预测", "盘前", "——————————————————————————"]

COLOR_UP = QColor(255, 0, 0)        # 涨：红
COLOR_DOWN = QColor(0, 255, 0)      # 跌：绿
COLOR_STALE = QColor(128, 128, 128)  # 过期数据：灰
COLOR_PRED = QColor(255, 165, 0)    # 预测：橙


# ----------------------------------------------------------------------
# NYSE 交易日历（无第三方依赖）
# ----------------------------------------------------------------------
# 临时休市（国葬、极端天气等），遇到新情况在此追加
NYSE_SPECIAL_CLOSURES = {
    date(2012, 10, 29), date(2012, 10, 30),  # 飓风桑迪
    date(2018, 12, 5),                        # 老布什国葬
    date(2025, 1, 9),                         # 卡特国葬
}


def _nth_weekday(year, month, weekday, n):
    d = date(year, month, 1)
    return d + timedelta(days=(weekday - d.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year, month, weekday):
    nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    d = nxt - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _easter(year):
    """Anonymous Gregorian algorithm"""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed(d):
    """周六 -> 周五，周日 -> 周一"""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


@lru_cache(maxsize=None)
def nyse_holidays(year):
    h = set()
    # 元旦：落在周日顺延周一；落在周六不补休（NYSE 规则）
    ny = date(year, 1, 1)
    if ny.weekday() == 6:
        h.add(date(year, 1, 2))
    elif ny.weekday() < 5:
        h.add(ny)
    h.add(_nth_weekday(year, 1, 0, 3))        # 马丁·路德·金日：1 月第 3 个周一
    h.add(_nth_weekday(year, 2, 0, 3))        # 总统日：2 月第 3 个周一
    h.add(_easter(year) - timedelta(days=2))  # 耶稣受难日
    h.add(_last_weekday(year, 5, 0))          # 阵亡将士纪念日：5 月最后一个周一
    if year >= 2022:
        h.add(_observed(date(year, 6, 19)))   # 六月节
    h.add(_observed(date(year, 7, 4)))        # 独立日
    h.add(_nth_weekday(year, 9, 0, 1))        # 劳动节：9 月第 1 个周一
    h.add(_nth_weekday(year, 11, 3, 4))       # 感恩节：11 月第 4 个周四
    h.add(_observed(date(year, 12, 25)))      # 圣诞节
    h |= {d for d in NYSE_SPECIAL_CLOSURES if d.year == year}
    return frozenset(h)


def is_trading_day(d):
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def prev_trading_day(d):
    d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def fmt_day(d):
    return f"{d.strftime('%Y-%m-%d')} 周{WEEKDAY_CN[d.weekday()]}"


# ----------------------------------------------------------------------
# 通用工具
# ----------------------------------------------------------------------
def pct_color(val):
    """与现有规则保持一致：>=0 红色，<0 绿色"""
    return COLOR_UP if val >= 0 else COLOR_DOWN


def get_tags_for_symbol(symbol, desc_data):
    for key in ["stocks", "etfs"]:
        for item in desc_data.get(key, []):
            if item.get("symbol") == symbol:
                return item.get("tag", [])
    return []


def execute_external_script(script_type, keyword):
    base_path = os.path.join(HOME, 'Coding/Financial_System')
    script_configs = {
        'blacklist': f'{base_path}/Operations/Insert_Blacklist.py',
        'similar': f'{base_path}/Query/Search_Similar_Tag.py',
        'tags': f'{base_path}/Operations/Editor_Tags.py',
        'input_earning': f'{base_path}/Operations/Insert_Earning_Manual.py',
        'editor_earning': f'{base_path}/Operations/Editor_Earning_DB.py',
        'event_input': f'{base_path}/Operations/Insert_Events.py',
        'event_editor': f'{base_path}/Operations/Editor_Events.py',
        'futu': os.path.join(HOME, 'Coding/ScriptEditor/Stock_CheckFutu.scpt'),
        'kimi': os.path.join(HOME, 'Coding/ScriptEditor/Check_Earning.scpt')
    }
    try:
        if script_type in ['futu', 'kimi']:
            subprocess.Popen(['osascript', script_configs[script_type], keyword])
        else:
            python_path = '/Library/Frameworks/Python.framework/Versions/Current/bin/python3'
            subprocess.Popen([python_path, script_configs[script_type], keyword])
    except Exception as e:
        QMessageBox.critical(None, "脚本执行错误", f"执行 '{script_type}' 失败:\n{e}")


def load_json(path):
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f, object_pairs_hook=OrderedDict)


def save_json_atomic(path, data):
    """原子写入 JSON，避免写到一半崩溃导致配置文件损坏"""
    dir_name = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def load_text_data(path):
    data = {}
    if not os.path.exists(path): return data
    with open(path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if ':' not in line: continue
            key, value = map(str.strip, line.split(':', 1))
            if not key: continue
            cleaned_key = key.split()[-1]
            data[cleaned_key] = tuple(p.strip() for p in value.split(',')) if ',' in value else value
    return data


def _to_epoch(v):
    """秒 / 毫秒时间戳 -> 秒；无效返回 0"""
    try:
        t = float(v)
    except (TypeError, ValueError):
        return 0.0
    return t / 1000.0 if t > 1e11 else max(t, 0.0)


def _parse_quote_record(key, q):
    if not isinstance(q, dict):
        return None
    sym = str(q.get("symbol") or key).strip().upper()
    if not sym:
        return None
    text = str(q.get("change_pct") or "").strip()
    num = q.get("change_pct_num")
    try:
        num = float(num) if num not in (None, "") else None
    except (TypeError, ValueError):
        num = None
    if num is None and text:
        try:
            num = float(text.replace('%', '').replace(',', '').replace('+', '').strip())
        except ValueError:
            num = None
    if not text and num is not None:
        text = f"{num:+.2f}%"
    if not text:
        return None
    return sym, {"text": text, "num": num, "last": str(q.get("last", "") or "")}


def load_premarket_data(path, live_path=LIVE_QUOTES_PATH):
    """
    合并 Earning 快照（watchlist_earning）与 G 键实时取数（quotes_live）。
    同一 symbol 取 updated_at 最新的一条。返回 (quotes_dict, main_meta)
    quotes_dict: {SYM: {"text", "num", "last", "ts", "live"}}
    """
    result, main_meta = {}, {}
    for p, is_live in ((path, False), (live_path, True)):
        if not os.path.exists(p):
            continue
        try:
            with open(p, 'r', encoding='utf-8') as f:
                raw = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            print(f"[警告] 读取行情失败: {p}\n{e}")
            continue
        if not isinstance(raw, dict):
            continue
        meta = raw.get("_meta") or {}
        if not is_live:
            main_meta = meta
        quotes = raw.get("quotes") or {}
        if not isinstance(quotes, dict):
            continue
        file_ts = _to_epoch(meta.get("updated_at"))
        for key, q in quotes.items():
            parsed = _parse_quote_record(key, q)
            if not parsed:
                continue
            sym, info = parsed
            info["ts"] = _to_epoch(q.get("updated_at")) or file_ts
            info["live"] = is_live
            old = result.get(sym)
            if old is None or info["ts"] >= old["ts"]:
                result[sym] = info
    return result, main_meta


def is_ts_today(ts, today):
    return ts <= 0 or date.fromtimestamp(ts) == today


def is_ts_after_close(ts, session_day):
    if ts <= 0:
        return True
    if US_EASTERN is not None:
        cutoff = datetime(session_day.year, session_day.month, session_day.day,
                          16, 0, tzinfo=US_EASTERN)
        return datetime.fromtimestamp(ts, tz=US_EASTERN) >= cutoff
    return date.fromtimestamp(ts) >= session_day


def _meta_str_date(meta):
    s = meta.get("updated_at_str")
    if isinstance(s, str) and len(s) >= 10:
        try:
            return datetime.strptime(s[:10], "%Y-%m-%d").date()
        except ValueError:
            pass
    return None


def is_meta_today(meta, today):
    """判断盘前数据是否为今天更新的；无法判断时视为今天（不误伤）"""
    ts = meta.get("updated_at")
    try:
        if ts is not None:
            return date.fromtimestamp(float(ts)) == today
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    d = _meta_str_date(meta)
    return d == today if d is not None else True


def is_meta_after_close(meta, session_day):
    """
    判断数据是否在 session_day 美东 16:00 收盘之后更新（即能反映盘后财报反应）。
    无法判断时视为有效（不误伤）。
    """
    ts = meta.get("updated_at")
    try:
        if ts is not None:
            ts = float(ts)
            if US_EASTERN is not None:
                cutoff = datetime(session_day.year, session_day.month, session_day.day,
                                  16, 0, tzinfo=US_EASTERN)
                return datetime.fromtimestamp(ts, tz=US_EASTERN) >= cutoff
            return date.fromtimestamp(ts) >= session_day
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    d = _meta_str_date(meta)
    return d >= session_day if d is not None else True


def fetch_mnspp_data_from_db(db_path, symbol):
    # 修复：sqlite3 的 with 只管事务不关连接，用 closing 确保关闭
    with closing(sqlite3.connect(db_path, timeout=60.0)) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT shares, marketcap, pe_ratio, pb FROM MNSPP WHERE symbol = ?", (symbol,))
        result = cursor.fetchone()
    return result if result else ("N/A", None, "N/A", "--")

def _norm_sym(s):
    """BRK.B / BRK-B / brk b 统一成 BRKB，用于匹配"""
    return re.sub(r'[^A-Z0-9]', '', str(s or '').upper())


def load_held_symbols(path=POSITIONS_PATH):
    """读取持仓文件，返回数量不为 0 的 symbol 集合（已归一化）；数量缺失时按持仓处理"""
    if not os.path.exists(path):
        return set()
    try:
        with open(path, 'r', encoding='utf-8') as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"[警告] 读取持仓失败: {e}")
        return set()
    if not isinstance(raw, dict):
        return set()
    held = set()
    for key, rec in raw.items():
        if str(key).startswith('_') or not isinstance(rec, dict):
            continue
        try:
            qty = float(str(rec.get('quantity', '')).replace(',', '').strip())
            is_held = qty != 0
        except ValueError:
            is_held = True
        if is_held:
            held.add(_norm_sym(key))
    return held

class SymbolButton(QPushButton):
    def __init__(self, text):
        super().__init__(text)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            mods = event.modifiers()
            if mods & Qt.KeyboardModifier.AltModifier:
                execute_external_script('similar', self.text())
                return
            elif mods & Qt.KeyboardModifier.ShiftModifier:
                execute_external_script('futu', self.text())
                return
        super().mousePressEvent(event)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.write_log = []  # 本次运行中实际写入数据库的记录
        self.setWindowTitle("Earnings 百分比处理")

        # 导航变量
        self.ordered_symbols_on_screen = []
        self.current_symbol_index = -1

        # 记录每个分栏的数量
        self.count_date2 = 0  # 前前交易日
        self.count_date1 = 0  # 上一交易日
        self.count_today = 0  # 今天

        # --- 日期：按交易日计算 ---
        today = date.today()
        self.today = today
        self.date1_d = prev_trading_day(today)          # 上一个交易日
        self.date2_d = prev_trading_day(self.date1_d)   # 再往前一个交易日
        self.date3_d = prev_trading_day(self.date2_d)   # Earning 回溯下限

        self.today_str = today.strftime("%Y-%m-%d")
        self.date1 = self.date1_d.strftime("%Y-%m-%d")
        self.date2 = self.date2_d.strftime("%Y-%m-%d")
        self.three_days_ago = self.date3_d.strftime("%Y-%m-%d")  # 沿用原变量名，语义为 date2 的前一交易日

        self.symbols_by_date = {self.today_str: [], self.date1: [], self.date2: []}
        self.symbol_to_period = {}
        self.symbol_note = {}  # 非交易日发布被顺延的提示

        if os.path.exists(TXT_PATH):
            seen = {k: set() for k in self.symbols_by_date}
            with open(TXT_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line: continue
                    parts = [p.strip() for p in line.split(":")]
                    if len(parts) < 3: continue
                    symbol, period, dt = parts[0], parts[1], parts[2]
                    try:
                        d = datetime.strptime(dt, "%Y-%m-%d").date()
                    except ValueError:
                        continue
                    bucket = self._bucket_for(d)
                    if bucket is None: continue
                    if symbol in seen[bucket]: continue  # 修复：重复行去重
                    seen[bucket].add(symbol)

                    eff_period = period
                    if not is_trading_day(d):
                        # 周末/假日发布：市场反应在下一交易日开盘，按 BMO 处理
                        eff_period = "BMO"
                        self.symbol_note[symbol] = f"原发布日 {fmt_day(d)}（非交易日，按下一交易日盘前处理）"
                    self.symbols_by_date[bucket].append((symbol, eff_period))
                    self.symbol_to_period[symbol] = eff_period

        desired_order = ['BMO', 'AMC', 'TNS']
        for dt in self.symbols_by_date:
            self.symbols_by_date[dt].sort(key=lambda x: (desired_order.index(x[1]) if x[1] in desired_order else 99, x[0]))

        self.symbol_to_sector = {}
        sectors = load_json(SECTORS_JSON_PATH)
        for sector_name, syms in sectors.items():
            for s in syms: self.symbol_to_sector[s] = sector_name

        self.description_data = load_json(DESCRIPTION_PATH)
        self.compare_data = load_text_data(COMPARE_DATA_PATH)
        self.panel_config = load_json(PANEL_CONFIG_PATH)
        self.panel_config_path = PANEL_CONFIG_PATH

        # 读取 polymarket 预测数据
        self.polymarket_data = {}
        if os.path.exists(POLYMARKET_TXT_PATH):
            with open(POLYMARKET_TXT_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if ":" in line:
                        sym, pct = line.split(":", 1)
                        self.polymarket_data[sym.strip().upper()] = pct.strip()

        # 盘前/盘后数据（在 refresh_data 中加载）
        self.premarket_data = {}
        self.premarket_meta = {}
        self.premarket_is_fresh = True   # 今天栏（盘前）
        self.postmarket_is_fresh = True  # 上一交易日栏（盘后）

        self.conn = sqlite3.connect(DB_PATH, timeout=60.0)
        self.conn.row_factory = sqlite3.Row
        self.cur = self.conn.cursor()

        QShortcut(QKeySequence(Qt.Key.Key_Escape), self).activated.connect(self.close)
        QShortcut(QKeySequence(Qt.Key.Key_Slash), self).activated.connect(self.show_search_dialog)
        self._init_ui()
        self.held_symbols = set()
        self.refresh_data()
        self._quote_sig = self._quotes_sig()
        self._quote_timer = QTimer(self)
        self._quote_timer.timeout.connect(self._reload_quotes_if_changed)
        self._quote_timer.start(3000)

    def _quotes_sig(self):
        return tuple(os.path.getmtime(p) if os.path.exists(p) else 0.0
                    for p in (FIRSTRADE_JSON_PATH, LIVE_QUOTES_PATH, POSITIONS_PATH))

    def _refresh_quote_cells(self):
        """只刷新盘前/盘后两列，不重建表格，避免打断导航索引"""
        self._load_premarket()
        for table, col, kind in ((self.table1, T1_COL_POST, "post"),
                                (self.table_today, T0_COL_PRE, "pre")):
            for row in range(table.rowCount()):
                w = table.cellWidget(row, COL_SYMBOL)
                if isinstance(w, SymbolButton):      # 跳过标签行
                    self._set_quote_cell(table, row, col, w.text(), kind)

    def _reload_quotes_if_changed(self):
        sig = self._quotes_sig()
        if sig != self._quote_sig:
            self._quote_sig = sig
            self._refresh_quote_cells()
            self.held_symbols = load_held_symbols()   # ★ 新增
            self._apply_held_marks()                  # ★ 新增

    def _bucket_for(self, d):
        """把发布日期映射到分栏：非交易日归入其后的第一个交易日所在分栏"""
        if self.date1_d < d <= self.today:
            return self.today_str
        if self.date2_d < d <= self.date1_d:
            return self.date1
        if self.date3_d < d <= self.date2_d:
            return self.date2
        return None

    def _init_ui(self):
        cw = QWidget()
        hlay = QHBoxLayout(cw)
        self.apply_stylesheet()

        self.table2 = QTableWidget(0, len(T2_HEADERS))
        self.table2.setHorizontalHeaderLabels(T2_HEADERS)

        self.table1 = QTableWidget(0, len(T1_HEADERS))
        self.table1.setHorizontalHeaderLabels(T1_HEADERS)

        self.table_today = QTableWidget(0, len(T0_HEADERS))
        self.table_today.setHorizontalHeaderLabels(T0_HEADERS)

        for t in [self.table2, self.table1, self.table_today]:
            t.verticalHeader().setVisible(False)
            t.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            t.customContextMenuRequested.connect(self.show_table_context_menu)

        hlay.addWidget(self._create_group(f"日期 {fmt_day(self.date2_d)} (已发布)", self.table2), 5)
        hlay.addWidget(self._create_group(f"日期 {fmt_day(self.date1_d)} (盘后 AMC)", self.table1), 5)
        hlay.addWidget(self._create_group(f"日期 {fmt_day(self.today)} (盘前 BMO)", self.table_today), 4)

        self.setCentralWidget(cw)
        self.resize(1500, 1000)
        self.center_window()

    def _create_group(self, title, table):
        gb = QGroupBox(title)
        lay = QVBoxLayout(gb)
        lay.addWidget(table)
        return gb

    # ------------------------------------------------------------------
    # 盘前/盘后数据相关
    # ------------------------------------------------------------------
    def _load_premarket(self):
        self.premarket_data, self.premarket_meta = load_premarket_data(FIRSTRADE_JSON_PATH)
        self.premarket_is_fresh = is_meta_today(self.premarket_meta, self.today)
        self.postmarket_is_fresh = is_meta_after_close(self.premarket_meta, self.date1_d)
        self._update_quote_headers()

    def _update_quote_headers(self):
        updated = self.premarket_meta.get("updated_at_str", "未知")
        specs = [
            (self.table1, T1_COL_POST, "盘后", self.postmarket_is_fresh,
             f"数据非 {self.date1} 收盘后更新，仅供参考"),
            (self.table_today, T0_COL_PRE, "盘前", self.premarket_is_fresh,
             "数据非今日更新，仅供参考"),
        ]
        for t, col, label, fresh, stale_msg in specs:
            tip = f"Firstrade {label}数据\n更新时间: {updated}\n条数: {len(self.premarket_data)}"
            if not fresh:
                tip += f"\n⚠️ {stale_msg}"
            hdr = t.horizontalHeaderItem(col)
            if hdr is None:
                hdr = QTableWidgetItem()
                t.setHorizontalHeaderItem(col, hdr)
            hdr.setText(label if fresh else f"{label}(旧)")
            hdr.setToolTip(tip)

    def _lookup_premarket(self, symbol):
        """兼容 BRK.B / BRK-B 等写法差异"""
        s = symbol.strip().upper()
        for k in (s, s.replace('-', '.'), s.replace('.', '-')):
            if k in self.premarket_data:
                return self.premarket_data[k]
        return None

    def _set_quote_cell(self, table, row, col, symbol, kind):
        """kind: 'pre' 盘前（今天）/ 'post' 盘后（上一交易日收盘后）"""
        info = self._lookup_premarket(symbol)
        item = QTableWidgetItem(info["text"] if info else "")
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        item.setFont(QFont("Arial", 14, QFont.Weight.Bold))
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        if info:
            ts = info.get("ts", 0)
            if kind == "pre":
                fresh = is_ts_today(ts, self.today)
            else:
                fresh = is_ts_after_close(ts, self.date1_d)
            if not fresh:
                item.setForeground(QBrush(COLOR_STALE))
            elif info["num"] is not None:
                item.setForeground(QBrush(pct_color(info["num"])))
            when = datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "未知"
            src = "实时取数(G)" if info.get("live") else "Earning 快照"
            tip = f"最新价: {info['last'] or 'N/A'}\n来源: {src}\n更新时间: {when}"
            if not fresh:
                tip += "\n⚠️ 数据可能已过期"
            item.setToolTip(tip)
        table.setItem(row, col, item)

    def _set_held_style(self, btn, held):
        """持仓股：通过动态属性 held 触发窗口级样式里的黄色边框"""
        value = "true" if held else "false"
        if btn.property("held") != value:
            btn.setProperty("held", value)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        note = self.symbol_note.get(btn.text(), "")
        btn.setToolTip(("★ 持仓股\n" + note).strip() if held else note)

    def _apply_held_marks(self):
        """遍历三个表格的 symbol 按钮，按当前持仓集合打标记（幂等，可重复调用）"""
        for table in (self.table2, self.table1, self.table_today):
            for row in range(table.rowCount()):
                w = table.cellWidget(row, COL_SYMBOL)
                if not isinstance(w, SymbolButton):
                    continue
                self._set_held_style(w, _norm_sym(w.text()) in self.held_symbols)

    def _set_pred_cell(self, table, row, symbol):
        pred_val = self.polymarket_data.get(symbol.upper(), "")
        pred_item = QTableWidgetItem(pred_val)
        pred_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        pred_item.setFont(QFont("Arial", 22, QFont.Weight.Bold))
        pred_item.setForeground(QBrush(COLOR_PRED))
        pred_item.setFlags(pred_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        table.setItem(row, COL_PRED, pred_item)

    def _make_symbol_button(self, table, row, symbol, period, idx):
        btn = SymbolButton(symbol)
        btn.setObjectName("SymbolButton")
        btn.setProperty("period", period)
        note = self.symbol_note.get(symbol)
        if note:
            btn.setToolTip(note)
        btn.clicked.connect(partial(self.on_symbol_button_clicked, symbol, idx))
        table.setCellWidget(row, COL_SYMBOL, btn)
        return btn

    def _make_pct_item(self, val):
        item = QTableWidgetItem(f"{val}")
        item.setFont(QFont("Arial", 14, QFont.Weight.Bold))
        item.setForeground(QBrush(pct_color(val)))
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        return item

    # ------------------------------------------------------------------
    # 搜索
    # ------------------------------------------------------------------
    def show_search_dialog(self):
        """按 / 键弹出搜索框"""
        from PyQt6.QtWidgets import QInputDialog
        text, ok = QInputDialog.getText(self, "搜索 Symbol", "请输入 Symbol（回车确认）:")
        if ok and text.strip():
            self.search_and_locate_symbol(text.strip().upper())

    def search_and_locate_symbol(self, symbol):
        """在三个表格中查找 Symbol 并定位+高亮"""
        for table in (self.table2, self.table1, self.table_today):
            for row in range(table.rowCount()):
                w = table.cellWidget(row, COL_SYMBOL)
                if isinstance(w, SymbolButton) and w.text().upper() == symbol:
                    table.setCurrentCell(row, COL_SYMBOL)
                    index = table.model().index(row, COL_SYMBOL)
                    table.scrollTo(index, table.ScrollHint.PositionAtCenter)
                    table.setFocus()
                    self.flash_highlight(w)
                    return
        QMessageBox.information(self, "未找到", f"未找到 Symbol: {symbol}")

    def flash_highlight(self, btn):
        """让按钮闪烁几次，提醒用户"""
        original_style = btn.property("_orig_style")
        if original_style is None:
            original_style = btn.styleSheet()
            btn.setProperty("_orig_style", original_style)
        highlight_style = original_style + "border: 3px solid #FFD700;"

        state = {"count": 0, "on": False}

        def toggle():
            try:
                if state["count"] >= 6:  # 闪 3 次
                    btn.setStyleSheet(original_style)
                    return
                btn.setStyleSheet(highlight_style if not state["on"] else original_style)
            except RuntimeError:
                return  # 修复：按钮已被销毁
            state["on"] = not state["on"]
            state["count"] += 1
            QTimer.singleShot(250, toggle)

        toggle()

    def refresh_data(self):
        self.ordered_symbols_on_screen.clear()
        self.current_symbol_index = -1
        self.count_date2 = 0
        self.count_date1 = 0
        self.count_today = 0

        self._load_premarket()
        self.held_symbols = load_held_symbols()

        self.table2.setRowCount(0)
        self.table1.setRowCount(0)
        self.table_today.setRowCount(0)
        self.process_date2()
        self.process_date1()
        self.process_today()
        self._apply_held_marks()

    # ------------------------------------------------------------------
    # 核心导航逻辑
    # ------------------------------------------------------------------
    def handle_chart_callback(self, symbol, action):
        if action in ('next', 'prev'):
            QTimer.singleShot(50, lambda: self.navigate_to_adjacent_symbol(action))

    def navigate_to_adjacent_symbol(self, direction):
        total = len(self.ordered_symbols_on_screen)
        if total == 0: return
        step = 1 if direction == 'next' else -1
        new_index = self.current_symbol_index
        if new_index < 0 and step == -1:
            new_index = 0
        for _ in range(total):
            new_index = (new_index + step) % total
            if self.ordered_symbols_on_screen[new_index] in self.symbol_to_sector:
                break
        else:
            return
        self.on_symbol_button_clicked(self.ordered_symbols_on_screen[new_index], btn_index=new_index)

    def on_symbol_button_clicked(self, symbol, btn_index=None):
        sector = self.symbol_to_sector.get(symbol)
        if not sector:
            QMessageBox.information(self, "无法绘图", f"{symbol} 未在 Sectors_All.json 中找到所属板块。")
            return

        if btn_index is not None:
            self.current_symbol_index = btn_index
        else:
            try: self.current_symbol_index = self.ordered_symbols_on_screen.index(symbol)
            except ValueError: self.current_symbol_index = -1

        compare_val = self.compare_data.get(symbol, "N/A")
        shares, mktcap, pe, pb = fetch_mnspp_data_from_db(DB_PATH, symbol)

        total_global = len(self.ordered_symbols_on_screen)
        idx = self.current_symbol_index

        if idx < self.count_date2:
            date_category = "前天"
            group_count = self.count_date2
            current_group_symbols = self.ordered_symbols_on_screen[0: self.count_date2]
        elif idx < (self.count_date2 + self.count_date1):
            date_category = "昨天"
            group_count = self.count_date1
            current_group_symbols = self.ordered_symbols_on_screen[self.count_date2: self.count_date2 + self.count_date1]
        else:
            date_category = "今天"
            group_count = self.count_today
            current_group_symbols = self.ordered_symbols_on_screen[self.count_date2 + self.count_date1:]

        period_code = self.symbol_to_period.get(symbol, "TNS")
        period_cn = PERIOD_CN_MAP.get(period_code, "?")

        same_period_symbols = [s for s in current_group_symbols if self.symbol_to_period.get(s) == period_code]
        period_total = len(same_period_symbols)
        try:
            local_period_idx = same_period_symbols.index(symbol) + 1
        except ValueError:
            local_period_idx = 0

        title = f"{date_category}/{period_cn}     {local_period_idx}/{period_total}/{group_count}/{total_global}"

        try:
            plot_financial_data(
                DB_PATH, sector, symbol, compare_val,
                (shares, pb), mktcap, pe,
                self.description_data, '1Y', False,
                callback=lambda action: self.handle_chart_callback(symbol, action),
                window_title_text=title
            )
        except Exception as e:
            QMessageBox.critical(self, "绘图失败", f"错误: {e}")

    def apply_stylesheet(self):
        self.setStyleSheet("""
            QPushButton#SymbolButton { background-color: #3498db; color: white; border: none; padding: 5px; border-radius: 4px; font-weight: bold; }
            QPushButton#SymbolButton[period="BMO"] { background-color: #7C9B67; color: black; }
            QPushButton#SymbolButton[period="AMC"] { background-color: #3498db; color: black; }
            QPushButton#SymbolButton[period="TNS"] { background-color: #2c3e50; color: white; }
            QPushButton#SymbolButton[held="true"] { border: 3px solid #FFD700; }
            QPushButton#ReplaceButton { background-color: #555555; color: white; border: none; padding: 5px 15px; border-radius: 4px; }
            QPushButton#ReplaceButton:disabled { background-color: #333333; color: #888888; }
        """)

    def _add_tag_row(self, table, row, tags):
        tag_str = ", ".join(tags) if tags else "无标签"
        insert_row = row + 1
        table.insertRow(insert_row)
        table.setSpan(insert_row, 0, 1, table.columnCount())
        lbl = QLabel(tag_str)
        lbl.setStyleSheet("color: lightyellow; font-size: 18pt; padding: 4px;")
        table.setCellWidget(insert_row, 0, lbl)
        table.setRowHeight(insert_row, 45)

    def _record_write(self, action, dt, symbol, pct, reason):
        """记录一次实际写库操作，输出到终端"""
        self.write_log.append((action, dt, symbol, pct))
        print(f"[{datetime.now():%H:%M:%S}] {action} | 日期={dt} | {symbol} | {pct}% | {reason}", flush=True)
        
    def _get_price(self, table, dt, sym):
        self.cur.execute(f"SELECT price FROM `{table}` WHERE date=? AND name=?", (dt, sym))
        r = self.cur.fetchone()
        return r["price"] if r else None

    def _get_prev_price(self, table, dt, sym):
        self.cur.execute(f"SELECT price FROM `{table}` WHERE name=? AND date<? ORDER BY date DESC LIMIT 1", (sym, dt))
        r = self.cur.fetchone()
        return r["price"] if r else None

    def auto_write_date1(self, symbol, pct, btn):
        self.cur.execute("SELECT 1 FROM Earning WHERE date=? AND name=?", (self.date1, symbol))
        if not self.cur.fetchone():
            self.cur.execute("INSERT INTO Earning (date, name, price) VALUES (?, ?, ?)", (self.date1, symbol, pct))
            self.conn.commit()
            self._record_write("写入", self.date1, symbol, pct,
                            "上一交易日 BMO 财报，自动写入")
        btn.setText("已写入")
        btn.setEnabled(False)

    def process_today(self):
        table = self.table_today
        tags_to_add = []
        for symbol, period in self.symbols_by_date[self.today_str]:
            if period != "BMO": continue
            self.ordered_symbols_on_screen.append(symbol)
            self.count_today += 1
            idx = len(self.ordered_symbols_on_screen) - 1

            row = table.rowCount()
            table.insertRow(row)
            self._make_symbol_button(table, row, symbol, period, idx)
            self._set_pred_cell(table, row, symbol)
            self._set_quote_cell(table, row, T0_COL_PRE, symbol, "pre")

            tags_to_add.append(get_tags_for_symbol(symbol, self.description_data))

        table.resizeColumnsToContents()
        for i in range(len(tags_to_add) - 1, -1, -1): self._add_tag_row(table, i, tags_to_add[i])

    def process_date1(self):
        table = self.table1
        tags_to_add = []
        for symbol, period in self.symbols_by_date[self.date1]:
            sector = self.symbol_to_sector.get(symbol)
            if not sector: continue
            p1 = self._get_price(sector, self.date1, symbol)
            p2 = self._get_prev_price(sector, self.date1, symbol)
            if p1 is None or not p2: continue
            pct = round((p1 - p2) / p2 * 100, 2)

            self.ordered_symbols_on_screen.append(symbol)
            self.count_date1 += 1
            idx = len(self.ordered_symbols_on_screen) - 1
            row = table.rowCount()
            table.insertRow(row)

            self._make_symbol_button(table, row, symbol, period, idx)
            self._set_pred_cell(table, row, symbol)
            self._set_quote_cell(table, row, T1_COL_POST, symbol, "post")
            table.setItem(row, T1_COL_PCT, self._make_pct_item(pct))

            rep_btn = QPushButton("写入")
            rep_btn.setObjectName("ReplaceButton")
            rep_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            rep_btn.clicked.connect(partial(self.on_replace_date1, symbol, pct, rep_btn))
            table.setCellWidget(row, T1_COL_OP, rep_btn)

            if period == "BMO": self.auto_write_date1(symbol, pct, rep_btn)
            tags_to_add.append(get_tags_for_symbol(symbol, self.description_data))

        table.resizeColumnsToContents()
        for i in range(len(tags_to_add) - 1, -1, -1): self._add_tag_row(table, i, tags_to_add[i])

    def process_date2(self):
        table = self.table2
        tags_to_add = []
        for symbol, period in self.symbols_by_date[self.date2]:
            sector = self.symbol_to_sector.get(symbol)
            if not sector: continue
            p1, p2 = self._get_price(sector, self.date1, symbol), self._get_price(sector, self.date2, symbol)
            if p1 is None or not p2: continue
            pct_new = round((p1 - p2) / p2 * 100, 2)

            self.cur.execute("SELECT price, date FROM Earning WHERE name=? AND date>=? ORDER BY date DESC LIMIT 1", (symbol, self.three_days_ago))
            rowr = self.cur.fetchone()
            old_pct = None
            if rowr and rowr["price"] is not None:
                try:
                    old_pct = round(float(rowr["price"]), 2)
                except (TypeError, ValueError):
                    old_pct = None
            if old_pct is not None:
                old_date, auto = rowr["date"], False
            else:
                if rowr is None:
                    self.cur.execute("INSERT INTO Earning (date, name, price) VALUES (?, ?, ?)", (self.date1, symbol, pct_new))
                    self.conn.commit()
                    old_date, auto = self.date1, True
                    self._record_write("写入", self.date1, symbol, pct_new,
                                    f"{self.date2} 发布，回溯窗口内无历史记录，自动补写")
                else:
                    # 记录存在但 price 无效：允许用户替换
                    old_date, auto = rowr["date"], False
                old_pct = pct_new if auto else 0.0

            self.ordered_symbols_on_screen.append(symbol)
            self.count_date2 += 1
            idx = len(self.ordered_symbols_on_screen) - 1
            row = table.rowCount()
            table.insertRow(row)

            self._make_symbol_button(table, row, symbol, period, idx)
            self._set_pred_cell(table, row, symbol)

            table.setItem(row, T2_COL_OLD, self._make_pct_item(old_pct))
            table.setItem(row, T2_COL_NEW, self._make_pct_item(pct_new))

            same = (round(pct_new, 2) == round(old_pct, 2))
            op_btn = QPushButton("已写入" if (auto or same) else "替换")
            op_btn.setObjectName("ReplaceButton")
            op_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            op_btn.setEnabled(not (auto or same))
            if op_btn.isEnabled():
                op_btn.clicked.connect(partial(self.on_replace_date2, symbol, pct_new, old_date, op_btn))
            table.setCellWidget(row, T2_COL_OP, op_btn)
            tags_to_add.append(get_tags_for_symbol(symbol, self.description_data))

        table.resizeColumnsToContents()
        for i in range(len(tags_to_add) - 1, -1, -1): self._add_tag_row(table, i, tags_to_add[i])

    def on_replace_date1(self, symbol, pct, btn):
        self.cur.execute("SELECT 1 FROM Earning WHERE date=? AND name=?", (self.date1, symbol))
        if self.cur.fetchone():
            if QMessageBox.question(self, "确认覆盖", f"覆盖 {symbol} 在 {self.date1} 的记录？") != QMessageBox.StandardButton.Yes:
                return
            self.cur.execute("UPDATE Earning SET price=? WHERE date=? AND name=?", (pct, self.date1, symbol))
            txt = "已覆盖"
        else:
            self.cur.execute("INSERT INTO Earning (date, name, price) VALUES (?, ?, ?)", (self.date1, symbol, pct))
            txt = "已写入"
        self.conn.commit()
        btn.setText(txt)
        btn.setEnabled(False)

    def on_replace_date2(self, symbol, new_pct, old_date, btn):
        msg = f"真的要把 {symbol} 在 {old_date} 的旧百分比替换成 {new_pct}% 吗？\n(记录将更新到 {self.date1})"
        if QMessageBox.question(self, "确认替换", msg) != QMessageBox.StandardButton.Yes:
            return
        try:
            self.cur.execute("DELETE FROM Earning WHERE date=? AND name=?", (old_date, symbol))
            self.cur.execute("INSERT INTO Earning (date, name, price) VALUES (?, ?, ?)", (self.date1, symbol, new_pct))
            self.conn.commit()
        except sqlite3.Error as e:
            self.conn.rollback()
            QMessageBox.critical(self, "数据库错误", f"替换失败:\n{e}")
            return
        btn.setText("已替换")
        btn.setEnabled(False)

        for r in range(self.table2.rowCount()):
            if self.table2.cellWidget(r, T2_COL_OP) is btn:
                item = self.table2.item(r, T2_COL_OLD)
                if item:
                    item.setText(str(new_pct))
                    item.setForeground(QBrush(pct_color(new_pct)))
                break

    def show_table_context_menu(self, pos):
        table = self.sender()
        row = table.rowAt(pos.y())
        if row == -1: return

        symbol = None
        for r in range(row, -1, -1):
            w = table.cellWidget(r, COL_SYMBOL)
            if isinstance(w, SymbolButton):
                symbol = w.text()
                break
        if not symbol: return

        menu = QMenu(self)
        move_menu = menu.addMenu("移动")
        for group in ["Must", "Today", "Short"]:
            cfg_val = self.panel_config.get(group, [])
            in_cfg = symbol in (cfg_val if isinstance(cfg_val, list) else cfg_val.keys())
            act = QAction(group, self)
            act.setEnabled(not in_cfg)
            act.triggered.connect(partial(self.copy_symbol_to_group, symbol, group))
            move_menu.addAction(act)

        menu.addSeparator()
        items = [
            ("新增事件", "event_input"), ("编辑 Tags", "tags"), ("编辑事件", "event_editor"),
            None,
            ("Kimi检索", "kimi"), ("富途搜索", "futu"), ("找相似", "similar"),
            None,
            ("新增 财报", "input_earning"), ("编辑 Earing 数据", "editor_earning"), ("加入黑名单", "blacklist")
        ]
        for item in items:
            if item is None: menu.addSeparator()
            else: menu.addAction(item[0], partial(execute_external_script, item[1], symbol))
        menu.exec(QCursor.pos())

    def copy_symbol_to_group(self, symbol, group, *_):
        cfg = self.panel_config
        if group not in cfg: cfg[group] = {}
        if isinstance(cfg[group], dict):
            cfg[group][symbol] = ""
        else:
            if symbol not in cfg[group]: cfg[group].append(symbol)
        try:
            save_json_atomic(self.panel_config_path, cfg)
        except Exception as e:
            QMessageBox.critical(self, "保存失败", f"写入配置文件失败:\n{e}")
            return
        QMessageBox.information(self, "成功", f"已复制 {symbol} 到 {group}")

    def center_window(self):
        qr = self.frameGeometry()
        cp = QApplication.primaryScreen().availableGeometry().center()
        qr.moveCenter(cp)
        self.move(qr.topLeft())

    def closeEvent(self, event):
        try:
            self.conn.close()
        except Exception:
            pass
        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)

    if "--headless" in sys.argv:
        # 无界面模式：构造 MainWindow 即完成所有自动写入，然后直接退出
        w = MainWindow()
        print(f"headless 运行结束，本次共写入 {len(w.write_log)} 条", flush=True)
        w.conn.close()
        sys.exit(0)

    # 原有的交互模式
    w = MainWindow()
    w.show()
    sys.exit(app.exec())