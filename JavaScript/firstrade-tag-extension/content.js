/* ============================================================================
 * Firstrade 助手 content script v5.2 (去除 Popover 浮窗，纯点击响应)
 *  1) Tag 徽章 + 一键看图（纯展示）
 *  2) 持仓抓取：仅 /app/positions      —— 开关 ftAutoPositions
 *  3) 订单痕迹：仅 /app/order-status    —— 开关 ftAutoOrders
 *     ★ 订单 LEAN schema：只回传 date/symbol/side/quantity/amount/price/st
 *       体积比老版本降约 90%；勾选 ftOrderVerbose 可恢复完整字段
 *  ★ 自选股（/app/watchlist）的抓取与批量补齐由 watchlist.js 负责
 *  ★ 三个自动开关互相独立，默认全部关闭
 * ==========================================================================*/
(() => {
  if (window.__FT_TAG_HELPER_V5__) return;
  window.__FT_TAG_HELPER_V5__ = true;

  const LOG_PREFIX = '[FT]';
  let DEBUG = false;
  let AUTO_POSITIONS = false;     // ★ 独立开关
  let AUTO_ORDERS = false;        // ★ 独立开关
  let ORDER_VERBOSE = false;      // ★ 订单是否保存完整字段（默认精简）
  let stockTagMap = {};
  let maxTags = 2;

  const log = (...a) => { if (DEBUG) console.log(LOG_PREFIX, ...a); };
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));

  /* ==================== 0. 页面闸门（双重校验） ==================== */
  const PAGE_RULES = [
    { key: 'positions', re: /\/positions?(\/|$|\?|#)/i },
    { key: 'orders', re: /\/order-status/i },
    { key: 'watchlist', re: /\/watchlist/i },
    { key: 'history', re: /\/history(\/|$|\?|#)/i }
  ];

  function detectPage() {
    const p = (location.pathname || '').toLowerCase();
    for (const r of PAGE_RULES) if (r.re.test(p)) return r.key;
    return null;
  }
  let PAGE = detectPage();

  const POSITION_COL_HINTS = ['allocationPercent', 'marketValue', 'gainlossPercent',
    'totalCost', 'changePercent', 'quantity', 'averageCost'];

  function colIdSet() {
    const s = new Set();
    document.querySelectorAll('[col-id]').forEach(el => s.add(el.getAttribute('col-id')));
    return s;
  }

  function gridLooksLike(kind) {
    const s = colIdSet();
    if (kind === 'history') return s.has('reportDate') && s.has('transStr');
    if (!s.has('symbol')) return false;
    if (kind === 'positions') {
      if (s.has('transaction') || s.has('statusCategory') || s.has('durationType')) return false;
      return POSITION_COL_HINTS.filter(c => s.has(c)).length >= 2;
    }
    if (kind === 'orders') {
      if (!s.has('transaction')) return false;
      return s.has('statusCategory') || s.has('limitPrice') || s.has('durationType');
    }
    return false;
  }

  const canScrapePositions = () => PAGE === 'positions' && gridLooksLike('positions');
  const canScrapeOrders = () => PAGE === 'orders' && gridLooksLike('orders');
  const canScrapeHistory = () => PAGE === 'history' && gridLooksLike('history');
  /* ★ 订单页「没有任何订单」空状态（此时页面没有表格/col-id，gridLooksLike 必为 false） */
  const NO_ORDER_RE = /您没有任何订单|没有任何订单|暂无订单|no orders|don'?t have any orders/i;
  function ordersPageEmpty() {
    if (PAGE !== 'orders') return false;
    const scope = document.querySelector('main') || document.body;
    const hit = Array.from(scope.querySelectorAll('h1,h2,h3,h4,p'))
      .some(el => NO_ORDER_RE.test(el.textContent || ''));
    if (!hit) return false;
    const rows = Array.from(document.querySelectorAll('[row-id]'))
      .filter(r => !r.closest('.ag-floating-top, .ag-floating-bottom')).length;
    return rows === 0;                       // 有数据行时以数据为准
  }

  /* 自选股自动化进行中 → 暂停一切 DOM 注入，减少干扰 */
  const automationBusy = () => window.__FT_AUTOMATION__ === true;

  /* ==================== 1. 缓存与通用工具 ==================== */
  const positionCache = Object.create(null);
  const orderCache = Object.create(null);
  let lastSentSig = '';
  let lastOrderSig = '';
  let syncTimer = null;
  let orderSyncTimer = null;

  /* ★ 白名单：只有这里列出的列才会落盘（顶层别名字段即最终 schema） */
  const COL_ALIAS = {
    quantity: 'quantity',
    changePercent: 'day_change',
    change: 'day_change_amount',
    gainlossPercent: 'gainloss',
    gainloss: 'gainloss_amount',
    totalCost: 'cost',
    allocationPercent: 'allocation',
    marketValue: 'market_value',
    last: 'last_price',
    price: 'last_price',
    lastPrice: 'last_price',
    averageCost: 'avg_cost',
    avgCost: 'avg_cost'
  };

  /* ★ 黑名单：这些列里是内嵌图表/样式表文本，体积大且无用 */
  const POSITION_COL_BLACKLIST = new Set(
    ['dayTrend', 'trend', 'chart', 'sparkline', 'actions', 'menu']);
  const MAX_CELL_LEN = 40;    // 超过这个长度的单元格文本一律视为噪音

  /* 持仓内容级签名（用于判断是否有变化） */
  function posSig(p) {
    if (!p) return '';
    return [p.cost, p.day_change, p.gainloss, p.gainloss_amount,
    p.quantity, p.market_value, p.allocation, p.avg_cost].join('|');
  }

  function safeSendMessage(msg) {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage(msg, (resp) => {
          if (chrome.runtime.lastError) {
            resolve({ ok: false, error: chrome.runtime.lastError.message });
            return;
          }
          resolve(resp || { ok: false, error: 'no response' });
        });
      } catch (e) { resolve({ ok: false, error: String(e) }); }
    });
  }

  function cleanText(el) {
    let t = (el.innerText || el.textContent || '');
    return t.replace(/\u00a0/g, ' ')
      .replace(/\s+/g, ' ')
      .replace(/(\d),\s+(\d)/g, '$1,$2')
      .trim();
  }

  const toNum = (s) => {
    if (s === null || s === undefined) return null;
    const m = String(s).replace(/\s/g, '').match(/-?\d[\d,]*\.?\d*/);
    return m ? parseFloat(m[0].replace(/,/g, '')) : null;
  };

  const pad2 = (n) => String(parseInt(n, 10)).padStart(2, '0');

  function parseUpdatedDate(txt) {
    if (!txt) return '';
    const head = String(txt).split(',')[0].trim();
    let m = head.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})$/);
    if (m) return `${m[3]}-${pad2(m[1])}-${pad2(m[2])}`;
    m = head.match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/);
    if (m) return `${m[1]}-${pad2(m[2])}-${pad2(m[3])}`;
    m = head.match(/^(\d{1,2})\/(\d{1,2})\/(\d{2})$/);
    if (m) return `20${m[3]}-${pad2(m[1])}-${pad2(m[2])}`;
    return '';
  }

  function symbolFromRowId(rowId) {
    if (!rowId) return '';
    const raw = String(rowId).split('|')[0].trim().toUpperCase();
    if (!/^[A-Z][A-Z0-9.\-]{0,9}$/.test(raw)) return '';
    return raw;
  }

  function extractSymbol(el) {
    let t = (el.textContent || '').trim().toUpperCase();
    if (!t) return '';
    t = t.split(/[\s\n\r\t/(]/)[0];
    return t.replace(/[^A-Z0-9.\-]/g, '');
  }

  function symbolFromCell(cell) {
    const tagged = cell.querySelector('[data-ft-symbol]');
    if (tagged && tagged.dataset.ftSymbol) return tagged.dataset.ftSymbol;
    const btn = cell.querySelector('button[data-tooltip-trigger]') ||
      cell.querySelector('button') ||
      cell.querySelector('[data-ref="eValue"]');
    if (!btn) return '';
    const clone = btn.cloneNode(true);
    clone.querySelectorAll('.ft-custom-tag-container').forEach(n => n.remove());
    return extractSymbol(clone);
  }

  /* ==================== 2. 右下角提示 Toast ==================== */
  function flashToast(text, ms) {
    let el = document.getElementById('ft-toast');
    if (!el) { el = document.createElement('div'); el.id = 'ft-toast'; document.body.appendChild(el); }
    el.textContent = text;
    el.classList.add('ft-toast-show');
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.remove('ft-toast-show'), Math.max(1200, Number(ms) || 2400));
  }
  window.__FT_TOAST__ = flashToast;      // 供 watchlist.js / ft_trade.js 复用（第二个参数 = 显示毫秒数）

  /* ==================== 3. 拉起本机 Python 图表 ==================== */
  async function triggerLocalChart(symbol) {
    if (!symbol) return;
    const resp = await safeSendMessage({ action: 'FT_PLOT', symbol, payload: {} });
    if (!resp.ok) {
      console.warn(`${LOG_PREFIX} 无法连接本地桥接服务(bridge_server.py 是否在运行?)：`, resp.error);
      flashToast(`❌ 桥接失败: ${resp.error}`);
    } else {
      log('图表已启动:', resp.data);
      flashToast(`📈 ${symbol} 已发送`);
    }
  }

  /* ==================== 4. 持仓抓取（仅 positions 页） ==================== */
  function scrapeGridData() {
    if (!canScrapePositions()) return 0;

    const rows = document.querySelectorAll('[row-id]');
    if (!rows.length) return 0;
    const buf = Object.create(null);

    rows.forEach((row) => {
      if (row.closest('.ag-floating-top, .ag-floating-bottom')) return;
      const sym = symbolFromRowId(row.getAttribute('row-id'));
      if (!sym) return;
      const rec = buf[sym] || (buf[sym] = { symbol: sym });
      row.querySelectorAll('[col-id]').forEach((cell) => {
        const col = cell.getAttribute('col-id');
        if (!col || col === 'symbol') return;
        if (POSITION_COL_BLACKLIST.has(col)) return;   // ★ 干掉 dayTrend 之类
        const alias = COL_ALIAS[col];
        if (!alias) return;                            // ★ 白名单之外一律不要
        const txt = cleanText(cell);
        if (!txt || txt === '--' || txt.length > MAX_CELL_LEN) return;
        rec[alias] = txt;
      });
    });

    let changed = 0;
    Object.keys(buf).forEach((sym) => {
      const rec = buf[sym];
      if (!(rec.cost || rec.day_change || rec.gainloss || rec.quantity)) return;
      const old = positionCache[sym];
      const merged = Object.assign({}, old || {}, rec);
      delete merged.raw;          // ★ 清掉历史遗留
      delete merged.updated_at;   // ★ 时间戳统一由文件 _meta 记录
      const oldSig = posSig(old);
      const newSig = posSig(merged);
      positionCache[sym] = merged;
      if (oldSig !== newSig) changed++;
    });

    if (changed > 0) {
      log('持仓抓取更新', changed, '条，累计', Object.keys(positionCache).length);
      if (AUTO_POSITIONS) debounceSync();
    }
    return Object.keys(buf).length;
  }

  /* ★ G 键：只抓一只股票的整行（白名单字段），并更新本页缓存 */
  function scrapeOneRow(sym) {
    const k = String(sym || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
    let rec = null;
    document.querySelectorAll('[row-id]').forEach((row) => {
      if (row.closest('.ag-floating-top, .ag-floating-bottom')) return;
      if (/\bag-row-level-[1-9]/.test(String(row.className || ''))) return;     // 跳过展开后的子行(税批)
      const s = symbolFromRowId(row.getAttribute('row-id'));
      if (!s || s.replace(/[^A-Z0-9]/g, '') !== k) return;
      rec = rec || { symbol: s };
      row.querySelectorAll('[col-id]').forEach((cell) => {
        const col = cell.getAttribute('col-id');
        if (!col || col === 'symbol' || POSITION_COL_BLACKLIST.has(col)) return;
        const alias = COL_ALIAS[col];
        if (!alias) return;
        const txt = cleanText(cell);
        if (!txt || txt === '--' || txt.length > MAX_CELL_LEN) return;
        rec[alias] = txt;
      });
    });
    if (rec) positionCache[rec.symbol] = Object.assign({}, positionCache[rec.symbol] || {}, rec);
    return rec;
  }

  /* ★ G 键：读持仓页全部行（白名单字段），只保留「日涨跌」已带 % 的记录 */
  async function collectPositionRows(scroll) {
    const out = Object.create(null);
    const grab = () => document.querySelectorAll('[row-id]').forEach((row) => {
      if (row.closest('.ag-floating-top, .ag-floating-bottom')) return;
      if (/\bag-row-level-[1-9]/.test(String(row.className || ''))) return;
      const s = symbolFromRowId(row.getAttribute('row-id'));
      if (!s) return;
      const rec = out[s] || (out[s] = { symbol: s });
      row.querySelectorAll('[col-id]').forEach((cell) => {
        const col = cell.getAttribute('col-id');
        if (!col || col === 'symbol' || POSITION_COL_BLACKLIST.has(col)) return;
        const alias = COL_ALIAS[col];
        if (!alias) return;
        const txt = cleanText(cell);
        if (!txt || txt === '--' || txt.length > MAX_CELL_LEN) return;
        rec[alias] = txt;
      });
    });
    grab();
    const sc = scroll ? gridScroller() : null;     // ★ 与「一键抓取」使用同一个滚动容器
    if (sc) {
      const original = sc.scrollTop;
      const step = Math.max(150, sc.clientHeight - 60);
      sc.scrollTop = 0; await sleep(200); grab();
      let guard = 0;
      while (guard++ < 200 && sc.scrollTop + sc.clientHeight < sc.scrollHeight - 2) {
        const before = sc.scrollTop;
        sc.scrollTop += step; await sleep(180); grab();
        if (sc.scrollTop === before) break;        // 滚不动就停，避免空转
      }
      sc.scrollTop = original;
    }
    Object.keys(out).forEach(k => {
      const r = out[k];
      if (!/%/.test(r.day_change || '')) { delete out[k]; return; }
      positionCache[k] = Object.assign({}, positionCache[k] || {}, r);
    });
    return out;
  }

  function signature() {
    return Object.keys(positionCache).sort()
      .map(k => `${k}:${posSig(positionCache[k])}`).join(';');
  }

  function buildPayload() {
    const out = {};
    Object.keys(positionCache).forEach(k => { out[k] = positionCache[k]; });
    return out;
  }

  function debounceSync(delay = 1200) {
    clearTimeout(syncTimer);
    syncTimer = setTimeout(() => { flushPositions(); }, delay);
  }

  async function flushPositions(force = false, overwrite = false) {
    const payload = buildPayload();
    if (!Object.keys(payload).length && !overwrite) return { ok: false, error: 'cache empty' };
    const sig = signature();
    if (!force && !overwrite && sig === lastSentSig) return { ok: true, data: { status: 'unchanged' } };
    const resp = await safeSendMessage({ action: 'FT_SYNC', payload, overwrite });
    if (resp.ok) { lastSentSig = sig; log('持仓已同步:', resp.data); }
    else log('持仓同步失败:', resp.error);
    return resp;
  }

  /* ==================== ★ 滚动容器自适应（修复：只抓到第一屏） ==================== */
  function gridScroller() {
    // 1) 从第一条真实数据行向上找，第一个「真的能滚」的祖先就是滚动容器
    const row = Array.from(document.querySelectorAll('[row-id]'))
      .find(r => !r.closest('.ag-floating-top, .ag-floating-bottom'));
    let el = row ? row.parentElement : null;
    while (el && el !== document.body && el !== document.documentElement) {
      const st = getComputedStyle(el);
      if (/(auto|scroll)/.test(st.overflowY) && el.scrollHeight > el.clientHeight + 4) return el;
      el = el.parentElement;
    }
    // 2) 兜底：AG Grid 的 viewport
    const vp = document.querySelector('.ag-body-viewport');
    if (vp && vp.scrollHeight > vp.clientHeight + 4) return vp;
    // 3) 再兜底：整页滚动
    const se = document.scrollingElement || document.documentElement;
    return se.scrollHeight > se.clientHeight + 4 ? se : null;
  }

  /* 通用扫描：每滚一步就调用一次 collect()，返回滚动诊断信息 */
  async function sweepGrid(collect) {
    const sc = gridScroller();
    const info = {
      scroller: sc ? String(sc.className || sc.tagName).slice(0, 60) : 'none',
      steps: 0, end: false
    };
    collect();
    if (!sc) { info.end = true; return info; }   // 没有可滚动的容器，说明数据本来就在一屏内

    const original = sc.scrollTop;
    sc.scrollTop = 0;
    await sleep(300);
    collect();

    let stuck = 0;
    while (info.steps < 400) {
      if (sc.scrollTop + sc.clientHeight >= sc.scrollHeight - 2) { info.end = true; break; }
      const before = sc.scrollTop;
      sc.scrollTop = before + Math.max(150, sc.clientHeight - 60);
      info.steps++;
      await sleep(250);
      collect();
      stuck = (sc.scrollTop === before) ? stuck + 1 : 0;
      if (stuck >= 3) break;                     // 连续 3 次滚不动，判定失败（info.end 保持 false）
    }
    await sleep(300);
    collect();
    sc.scrollTop = original;
    return info;
  }

  /* ==================== ★ 分页支持（AG Grid 分页条） ==================== */
  function gridPagingInfo() {
    const root = document.querySelector('.ag-paging-panel');
    if (!root) return null;
    const num = (ref) => {
      const el = root.querySelector(`[data-ref="${ref}"]`);
      if (!el) return null;
      const n = parseInt(cleanText(el).replace(/[,\s]/g, ''), 10);
      return Number.isFinite(n) ? n : null;
    };
    return {
      first: num('lbFirstRowOnPage'),   // 本页第一行序号，例如 201
      last: num('lbLastRowOnPage'),     // 本页最后一行序号，例如 202
      total: num('lbRecordCount')       // 总记录数，例如 202
    };
  }

  function gridPagingBtn(ref) {
    const root = document.querySelector('.ag-paging-panel');
    return root ? root.querySelector(`[data-ref="${ref}"]`) : null;
  }

  const pagingBtnOff = (b) => !b || b.disabled ||
    b.getAttribute('aria-disabled') === 'true' || b.classList.contains('ag-disabled');

  /* 返回：'moved' 已翻页 | 'last' 已是末页 | 'nobtn' 没有按钮 | 'stuck' 点了没反应 */
  async function gotoGridPage(ref, prevFirst) {
    const btn = gridPagingBtn(ref);
    if (!btn) return 'nobtn';
    if (pagingBtnOff(btn)) return 'last';
    btn.click();
    const t0 = Date.now();
    while (Date.now() - t0 < 10000) {
      await sleep(300);
      const pg = gridPagingInfo();
      if (pg && pg.first !== prevFirst) { await sleep(600); return 'moved'; }
    }
    return 'stuck';
  }

  /* 抓完后回到第 1 页，让网页恢复原来的视图 */
  async function gotoFirstGridPage() {
    for (let i = 0; i < 30; i++) {
      const pg = gridPagingInfo();
      if (!pg || pg.first === null || pg.first <= 1) return;
      if ((await gotoGridPage('btFirst', pg.first)) !== 'moved') return;
    }
  }

  async function fullScan() {
    if (!canScrapePositions()) {
      return { ok: false, error: `当前页面不是持仓页（PAGE=${PAGE}），已拒绝抓取` };
    }
    for (const sym of Object.keys(positionCache)) delete positionCache[sym];
    lastSentSig = '';

    const pages = [];
    let stopReason = 'maxpages';
    let allSwept = true;

    for (let guard = 0; guard < 30; guard++) {          // 最多 30 页，防止死循环
      const sweep = await sweepGrid(scrapeGridData);    // 滚动读完当前页
      if (!sweep.end) allSwept = false;

      const pg = gridPagingInfo();
      pages.push({ page: pages.length + 1, first: pg?.first, last: pg?.last, total: pg?.total, steps: sweep.steps });
      console.log('[FT] 持仓分页', pages[pages.length - 1]);

      // 没有分页条，或已读到总数，就结束
      if (!pg || pg.total === null || pg.last === null || pg.last >= pg.total) {
        stopReason = 'done';
        break;
      }

      const nx = await gotoGridPage('btNext', pg.first);
      if (nx !== 'moved') { stopReason = nx; break; }   // 'stuck' / 'nobtn' / 'last' 都视为未完成
    }

    const finalPg = gridPagingInfo();
    const total = finalPg ? finalPg.total : null;
    const n = Object.keys(positionCache).length;
    const complete = allSwept && stopReason === 'done' &&
      (total === null || (finalPg.last ?? 0) >= total);

    await gotoFirstGridPage();                          // 无论成败都切回第 1 页

    if (!complete) {
      flashToast(`⚠️ 持仓未完整抓取（${n}/${total ?? '?'}，原因：${stopReason}），未写入本机，请重试`, 4000);
      return { ok: false, error: `分页未读完（原因：${stopReason}）`, pages, total, count: n };
    }

    const r = await flushPositions(true, true);
    flashToast(`${r.ok ? '✅' : '❌'} 已抓取 ${n} 只持仓（共 ${pages.length} 页，页面总数 ${total ?? '?'}）`, 3000);
    return Object.assign({}, r, { pages, total, count: n, stopReason: 'done' });
  }

  async function fullScanOrders() {
    PAGE = detectPage();
    if (ordersPageEmpty()) {
      await sleep(1200);                     // 再确认一次，避免加载中的瞬时状态
      if (ordersPageEmpty()) {
        flashToast('ℹ️ 订单页为空（您没有任何订单）');
        return { ok: true, empty: true, sweep: { steps: 0, end: true } };
      }
    }
    if (!canScrapeOrders()) {
      return { ok: false, error: `当前页面不是订单页（PAGE=${PAGE}），已拒绝抓取` };
    }
    const sweep = await sweepGrid(scrapeOrderGrid);
    const r = await flushOrders(true);
    const n = Object.keys(orderCache).length;
    flashToast(`${sweep.end ? '✅' : '⚠️'} 已抓取 ${n} 笔订单（滚动 ${sweep.steps} 次` +
      `${sweep.end ? '' : '，未确认到底'}）`);
    return Object.assign({}, r, { sweep });
  }

  /* ==================== 5. 订单痕迹抓取（仅 order-status 页，LEAN） ==================== */
  const ORDER_FIELD_COLS = {
    updated: ['updated', 'updatedTime', 'updateTime', 'time', 'date'],
    side: ['transaction', 'action', 'side'],
    qty: ['0', 'quantity', 'qty', 'amount', 'dollarAmount', 'orderAmount'],
    priceType: ['priceType'],
    price: ['limitPrice', 'price', 'stopPrice'],
    duration: ['durationType'],
    instruction: ['instructionType'],
    status: ['statusCategory', 'status', 'orderStatus']
  };

  /* 状态 → 单字符码：F 已成交 / C 取消拒绝 / P 待成交 / X 未知 */
  const ST_FILLED = /已成交|已执行|成交|filled|executed|partial/i;
  const ST_CANCEL = /取消|撤销|撤单|拒绝|失效|过期|无效|作废|cancel|reject|expire|void/i;
  const ST_PENDING = /待|挂单|未成交|排队|已提交|open|pending|queued|working|accept/i;

  function statusCode(txt) {
    const s = String(txt || '');
    if (!s) return 'X';
    if (ST_FILLED.test(s)) return 'F';     // 「部分成交后取消」优先算有成交
    if (ST_CANCEL.test(s)) return 'C';
    if (ST_PENDING.test(s)) return 'P';
    return 'X';
  }

  function pickCol(raw, keys) {
    for (const k of keys) {
      if (raw[k] !== undefined && raw[k] !== null && raw[k] !== '') return raw[k];
    }
    return '';
  }

  function orderSig(o) {
    if (!o) return '';
    return [o.date, o.side, o.quantity, o.amount, o.price, o.st].join('|');
  }

  function normalizeOrder(rec) {
    const raw = rec.raw || {};
    const updatedTxt = pickCol(raw, ORDER_FIELD_COLS.updated);
    const date = parseUpdatedDate(updatedTxt);
    const sideTxt = pickCol(raw, ORDER_FIELD_COLS.side);
    let side = '';
    if (/买|buy|bought/i.test(sideTxt)) side = 'buy';
    else if (/卖|sell|sold/i.test(sideTxt)) side = 'sell';

    const sym = rec.symbol || '';
    if (!sym || !date || !side) return false;

    let qtyTxt = pickCol(raw, ORDER_FIELD_COLS.qty);
    if (!qtyTxt && raw['@3']) qtyTxt = raw['@3'];
    const isDollar = /\$/.test(qtyTxt);
    const qtyNum = toNum(qtyTxt);
    const price = toNum(pickCol(raw, ORDER_FIELD_COLS.price));
    const statusTxt = pickCol(raw, ORDER_FIELD_COLS.status);

    let amount = null, quantity = null, source = 'unknown';
    if (isDollar && qtyNum !== null) { amount = qtyNum; source = 'dollar'; }
    else if (qtyNum !== null) {
      quantity = qtyNum;
      if (price !== null && price > 0) { amount = qtyNum * price; source = 'qty*price'; }
      else source = 'qty_only';
    }

    const key = rec.row_id ? String(rec.row_id)
      : `${date}|${sym}|${side}|${qtyTxt}|${price}`;

    /* ---------- LEAN：只保留图表真正需要的字段 ---------- */
    const out = { symbol: sym, side: side, date: date, st: statusCode(statusTxt) };
    if (quantity !== null) out.quantity = quantity;
    if (amount !== null) out.amount = Math.round(amount * 100) / 100;
    if (price !== null) out.price = price;

    /* ---------- 可选：完整字段（默认关闭，体积大 ~10 倍） ---------- */
    if (ORDER_VERBOSE) {
      out.order_id = rec.row_id || '';
      out.side_text = sideTxt;
      out.datetime = updatedTxt;
      out.status = statusTxt;
      out.amount_source = source;
      out.quantity_text = qtyTxt;
      out.price_type = pickCol(raw, ORDER_FIELD_COLS.priceType);
      out.duration = pickCol(raw, ORDER_FIELD_COLS.duration);
      out.instruction = pickCol(raw, ORDER_FIELD_COLS.instruction);
      out.raw = raw;
    }

    const old = orderCache[key];
    orderCache[key] = out;                 // 直接替换，避免旧胖字段残留
    return !old || orderSig(old) !== orderSig(out);
  }

  function scrapeOrderGrid() {
    if (!canScrapeOrders()) return 0;
    const rows = document.querySelectorAll('[row-id]');
    if (!rows.length) return 0;

    const buf = Object.create(null);
    rows.forEach((row) => {
      if (row.closest('.ag-floating-top, .ag-floating-bottom')) return;
      const rid = row.getAttribute('row-id');
      if (!rid) return;
      const rec = buf[rid] || (buf[rid] = { row_id: rid, raw: {} });
      row.querySelectorAll('[col-id]').forEach((cell) => {
        const col = cell.getAttribute('col-id');
        if (!col) return;
        if (col === 'symbol') {
          const sym = symbolFromCell(cell);
          if (sym) rec.symbol = sym;
          return;
        }
        const txt = cleanText(cell);
        if (!txt) return;
        rec.raw[col] = txt;
        const ci = cell.getAttribute('aria-colindex');
        if (ci) rec.raw['@' + ci] = txt;
      });
    });

    let changed = 0;
    Object.keys(buf).forEach((rid) => { if (normalizeOrder(buf[rid])) changed++; });
    if (changed > 0) {
      log('订单抓取更新', changed, '条，累计', Object.keys(orderCache).length);
      if (AUTO_ORDERS) debounceOrderSync();
    }
    return Object.keys(buf).length;
  }

  function debounceOrderSync(delay = 1500) {
    clearTimeout(orderSyncTimer);
    orderSyncTimer = setTimeout(() => { flushOrders(); }, delay);
  }

  async function flushOrders(force = false) {
    const payload = {};
    Object.keys(orderCache).forEach(k => { payload[k] = orderCache[k]; });
    const n = Object.keys(payload).length;
    if (!n) return { ok: false, error: 'order cache empty' };
    const sig = Object.keys(payload).sort()
      .map(k => k + ':' + orderSig(payload[k])).join(';');
    if (!force && sig === lastOrderSig) return { ok: true, data: { status: 'unchanged' } };
    const resp = await safeSendMessage({
      action: 'FT_SYNC_ORDERS', payload, verbose: ORDER_VERBOSE
    });
    if (resp.ok) { lastOrderSig = sig; log('订单已追加:', resp.data); }
    else log('订单同步失败:', resp.error);
    return resp;
  }

  /* ==================== 5b. ★ 账户记录页 /app/history（订单页为空时的兜底） ====================
   * 只抓「最新一个有买卖记录的日期」（可选再往前多抓 N 天，默认 0），自动翻页直到越过目标日期。
   * 字段映射与 Firstrade_order.py 完全一致：
   *   reportDate→date  transStr→side  symbol→symbol  quantity→quantity  amount→amount  tradePrice→price  st 固定 F
   * ======================================================================== */
  const HIST_DEFAULT_EXTRA = 0;         // 最新交易日之外，再往前多抓几天
  const HIST_MAX_PAGES = 10;
  const HIST_PAGE_SIZE_HINT = 20;       // 网页每页行数（仅用于判断「没翻页按钮但满页」是否可能被截断）
  const HIST_AMOUNT_DECIMALS = 0;       // 与 Firstrade_order.py 的 AMOUNT_DECIMALS 保持一致
  const HIST_PRICE_DECIMALS = 0;        // 与 Firstrade_order.py 的 PRICE_DECIMALS 保持一致（想保留小数改成 2）
  const HIST_ST = 'F';
  const HIST_SIDE = {
    '买进': 'buy', '买入': 'buy', buy: 'buy', bought: 'buy',
    '卖出': 'sell', sell: 'sell', sold: 'sell'
  };

  function histNum(txt) {
    let s = String(txt == null ? '' : txt).replace(/−/g, '-').replace(/[,$\s]/g, '');
    if (/^\(.*\)$/.test(s)) s = '-' + s.slice(1, -1);
    if (!/^[-+]?(\d+\.?\d*|\.\d+)$/.test(s)) return null;
    return Number(s);
  }
  const histRound = (n, dec) => { const f = Math.pow(10, dec); return Math.round(Math.abs(n) * f + 1e-9) / f; };

  /* 'YYYY-MM-DD' 往前推 n 天 */
  function shiftIso(iso, n) {
    const [y, m, d] = String(iso).split('-').map(Number);
    const dt = new Date(y, (m || 1) - 1, d || 1, 12, 0, 0, 0);
    dt.setDate(dt.getDate() - n);
    return `${dt.getFullYear()}-${pad2(dt.getMonth() + 1)}-${pad2(dt.getDate())}`;
  }

  const histSideOf = (cells) => {
    const tx = String((cells && cells.transStr) || '').trim();
    return HIST_SIDE[tx] || HIST_SIDE[tx.toLowerCase()] || '';
  };

  function histSymbol(cell) {
    const clone = cell.cloneNode(true);
    clone.querySelectorAll('.ft-custom-tag-container').forEach(n => n.remove());
    const t = extractSymbol(clone);
    if (/^[A-Z][A-Z0-9.\-]{0,9}$/.test(t)) return t;
    const tagged = cell.querySelector('[data-ft-symbol]');
    return tagged && tagged.dataset.ftSymbol ? tagged.dataset.ftSymbol.toUpperCase() : '';
  }

  /* 按 row-id 合并左固定列 / 滚动列 */
  function collectHistoryRows(buf) {
    document.querySelectorAll('.ag-row[row-id]').forEach((row) => {
      if (row.closest('.ag-floating-top, .ag-floating-bottom')) return;
      const id = row.getAttribute('row-id');
      if (!id) return;
      const rec = buf[id] || (buf[id] = {
        id, idx: parseInt(row.getAttribute('aria-rowindex') || '0', 10), cells: {}
      });
      row.querySelectorAll('[role="gridcell"][col-id]').forEach((cell) => {
        const col = cell.getAttribute('col-id');
        if (!col) return;
        rec.cells[col] = col === 'symbol' ? histSymbol(cell) : cleanText(cell);
      });
    });
  }

  const histDomSig = () => Array.from(document.querySelectorAll('.ag-row[row-id]'))
    .map(r => r.getAttribute('row-id') + ':' + (r.textContent || '')).join('|');

  /* 「下一页」按钮：多种选择器 + 文字兜底（排除弹窗里的日历翻月按钮） */
  const HIST_NEXT_SEL = [
    'button[aria-label*="下一页"]', 'button[aria-label*="下页"]', 'button[aria-label*="next" i]',
    '[data-ref="btNext"]', '.ag-paging-button[aria-label*="Next"]',
    '[data-pagination-next]', '[data-pagination-next-button]'
  ].join(',');
  const HIST_NEXT_TXT = /^(下一页|下页|next|›|»|>)$/i;
  const histBtnOff = (b) => b.disabled || b.getAttribute('aria-disabled') === 'true' ||
    b.hasAttribute('data-disabled') || b.classList.contains('ag-disabled');

  function histNextBtn() {
    const ok = (b) => b && !b.closest('[role="dialog"], #ft-trade-layer, #ft-wl-hud');
    const bySel = Array.from(document.querySelectorAll(HIST_NEXT_SEL)).find(ok);
    if (bySel) return bySel;
    return Array.from(document.querySelectorAll('button, [role="button"]'))
      .find(b => ok(b) && HIST_NEXT_TXT.test(cleanText(b))) || null;
  }

  /* 返回：'moved' 已翻页 | 'nobtn' 没有翻页控件 | 'last' 已是最后一页 | 'stuck' 点了但内容没变 */
  async function histNextPage() {
    const btn = histNextBtn();
    if (!btn) return 'nobtn';
    if (histBtnOff(btn)) return 'last';
    const before = histDomSig();
    btn.click();
    const t0 = Date.now();
    while (Date.now() - t0 < 10000) {
      await sleep(300);
      if (histDomSig() !== before) { await sleep(500); return 'moved'; }
    }
    return 'stuck';
  }

  async function fullScanHistory(extraDays) {
    PAGE = detectPage();
    if (!canScrapeHistory()) {
      return { ok: false, error: `当前页面不是账户记录页或表格未加载（PAGE=${PAGE}），已拒绝抓取` };
    }
    const nn = parseInt(extraDays, 10);
    const extra = Number.isFinite(nn) && nn >= 0 ? nn : HIST_DEFAULT_EXTRA;

    /* 1) 读取：滚动 + 翻页；边读边确定「最新买卖日」，越过 (最新买卖日 - extra) 就停
     *    （表格按日期倒序；第一页若全是股息/利息等非买卖行，则继续翻页直到找到第一个买卖日） */
    const raw = [];
    let pages = 0, allEnd = true, latest = null, cutoff = null;
    let stopReason = 'maxpages', lastPageRows = 0, lastOldest = null;
    while (pages < HIST_MAX_PAGES) {
      const buf = Object.create(null);
      const sw = await sweepGrid(() => collectHistoryRows(buf));
      pages++;
      if (!sw.end) allEnd = false;
      const rows = Object.values(buf).sort((a, b) => a.idx - b.idx);
      let oldest = null;
      rows.forEach((r) => {
        raw.push(r);
        const dt = parseUpdatedDate(r.cells.reportDate);
        if (!dt) return;
        if (!oldest || dt < oldest) oldest = dt;
        if (histSideOf(r.cells) && (!latest || dt > latest)) latest = dt;
      });
      lastPageRows = rows.length; lastOldest = oldest;
      cutoff = latest ? shiftIso(latest, extra) : null;
      if (!rows.length) { stopReason = 'empty'; break; }
      if (cutoff && oldest && oldest < cutoff) { stopReason = 'passed'; break; }   // 已越过目标日期
      const nx = await histNextPage();
      if (nx !== 'moved') { stopReason = nx; break; }
    }
    /* 可能没抓全：翻页卡住 / 到达页数上限 / 没找到翻页按钮但本页已满且仍在目标日期内 */
    const truncated = !!cutoff && stopReason !== 'passed' && (
      stopReason === 'stuck' || stopReason === 'maxpages' ||
      (stopReason === 'nobtn' && lastPageRows >= HIST_PAGE_SIZE_HINT && lastOldest && lastOldest >= cutoff));

    /* 2) 转换：只留买/卖，其它（股息、利息、转账…）跳过；只要 >= cutoff 的 */
    const records = [], skippedTypes = {};
    let badRows = 0;
    if (cutoff) {
      raw.forEach((r) => {
        const c = r.cells;
        const date = parseUpdatedDate(c.reportDate);
        if (!date || date < cutoff) return;
        const side = histSideOf(c);
        if (!side) {
          const k = String(c.transStr || '').trim() || '(空)';
          skippedTypes[k] = (skippedTypes[k] || 0) + 1;
          return;
        }
        const symbol = String(c.symbol || '').trim().toUpperCase();
        const qty = histNum(c.quantity), amt = histNum(c.amount), px = histNum(c.tradePrice);
        if (!symbol || qty === null || amt === null || px === null) { badRows++; return; }
        records.push({
          symbol, side, date,
          quantity: Math.abs(qty),
          amount: histRound(amt, HIST_AMOUNT_DECIMALS),
          price: histRound(px, HIST_PRICE_DECIMALS),
          st: HIST_ST
        });
      });
    }

    /* 3) 交给后台 → bridge_server 去重 + 分配 key */
    let server = null;
    if (records.length) server = await safeSendMessage({ action: 'FT_SYNC_HISTORY', payload: records });
    const sd = (server && server.data) || {};
    const span = latest ? (cutoff !== latest ? `${cutoff}~${latest}` : latest) : '';
    flashToast(records.length
      ? `${server && server.ok ? '✅' : '❌'} 账户记录 ${span}：买卖 ${records.length} 笔，新增 ${sd.added ?? '?'} / 已存在 ${sd.skipped ?? '?'}` +
      (truncated ? '（⚠ 可能没翻完）' : '')
      : `ℹ️ 账户记录里没有找到买卖记录`, 3200);
    return {
      ok: true, latest, cutoff, extraDays: extra, pages, rawRows: raw.length, count: records.length,
      skippedTypes, badRows, sweepEnd: allEnd, stopReason, truncated, server
    };
  }

  /* ==================== 6. 标签匹配与注入（纯展示，仅点击看图） ==================== */
  function getTagsForSymbol(symbol) {
    if (!symbol) return [];
    if (stockTagMap[symbol]) return stockTagMap[symbol];
    if (symbol.includes('.')) {
      const alt = symbol.replace(/\./g, '-');
      if (stockTagMap[alt]) return stockTagMap[alt];
    }
    if (symbol.includes('-')) {
      const alt = symbol.replace(/-/g, '.');
      if (stockTagMap[alt]) return stockTagMap[alt];
    }
    return [];
  }

  function loadSettings() {
    chrome.storage.local.get(
      ['stockData', 'maxTags', 'ftDebug', 'ftAutoPositions', 'ftAutoOrders',
        'ftAutoScrape', 'ftOrderVerbose', 'ftSymColor'],
      (res) => {
        stockTagMap = res.stockData || {};
        maxTags = res.maxTags || 2;
        DEBUG = !!res.ftDebug;
        ORDER_VERBOSE = res.ftOrderVerbose === true;
        SYM_COLOR = res.ftSymColor !== false;
        const legacy = res.ftAutoScrape === true;
        AUTO_POSITIONS = res.ftAutoPositions === undefined ? legacy : res.ftAutoPositions === true;
        AUTO_ORDERS = res.ftAutoOrders === undefined ? legacy : res.ftAutoOrders === true;
        log('设置已加载 AUTO_POSITIONS=', AUTO_POSITIONS, 'AUTO_ORDERS=', AUTO_ORDERS,
          'ORDER_VERBOSE=', ORDER_VERBOSE, 'SYM_COLOR=', SYM_COLOR, 'PAGE=', PAGE);
        clearAllTags();
        scheduleInject();
        refreshAttrs();
      });
  }

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== 'local') return;
    if (changes.stockData || changes.maxTags || changes.ftDebug || changes.ftOrderVerbose ||
      changes.ftAutoPositions || changes.ftAutoOrders || changes.ftAutoScrape || changes.ftSymColor) loadSettings();
  });

  function clearAllTags() {
    document.querySelectorAll('.ft-custom-tag-container').forEach(el => el.remove());
  }

  function buildTagContainer(symbol, tags) {
    const box = document.createElement('span');
    box.className = 'ft-custom-tag-container';
    box.dataset.ftSymbol = symbol;

    if (tags && tags.length) {
      const shown = tags.slice(0, maxTags);
      shown.forEach((txt) => {
        const s = document.createElement('span');
        s.className = 'ft-custom-tag-badge';
        s.textContent = txt;
        box.appendChild(s);
      });
      if (tags.length > shown.length) {
        const more = document.createElement('span');
        more.className = 'ft-custom-tag-badge ft-custom-tag-more';
        more.textContent = `+${tags.length - shown.length}`;
        box.appendChild(more);
      }
    } else {
      const only = document.createElement('span');
      only.className = 'ft-custom-tag-badge ft-custom-tag-chart';
      only.textContent = '📈';
      box.appendChild(only);
    }

    // ★ 关键：移除了 mouseenter 和 mouseleave 浮窗监听，仅保留点击看图
    box.addEventListener('click', (e) => {
      e.stopPropagation(); e.preventDefault();
      triggerLocalChart(symbol);
    });
    return box;
  }

  /* ==================== 6b. ★ 代码着色（分组归属 / 持仓） ====================
   * 持仓页：卖卖卖 > 买/买买 > Earning > 原色
   * 自选股页：持仓且在 Earning > 持仓 > 在 Earning（当前不在 Earning 分组时）> 原色
   * ======================================================================== */
  let SYM_COLOR = true;
  const SYM_CLS = ['ft-sym-buy', 'ft-sym-sell', 'ft-sym-earn', 'ft-sym-held', 'ft-sym-held-earn'];
  const COLOR_BUY = ['买', '买买', 'Must'];
  const COLOR_SELL = ['卖卖卖'];
  const normG = (s) => String(s || '').replace(/[（(][^）)]*[）)]\s*$/, '').replace(/\s+/g, '').toUpperCase();
  const nk = (s) => String(s || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
  const ATTR = { mem: Object.create(null), held: new Set(), memOk: false, posOk: false };
  const COLOR_CTX = { onEarn: false };
  let attrBusy = false, attrDirtyTimer = null;

  async function refreshAttrs() {
    if (!SYM_COLOR || (PAGE !== 'positions' && PAGE !== 'watchlist') || attrBusy) return;
    attrBusy = true;
    try {
      const [m, p] = await Promise.all([
        safeSendMessage({ action: 'FT_SERVER_MEMBERSHIP' }),
        PAGE === 'watchlist' ? safeSendMessage({ action: 'FT_SERVER_POSITIONS' }) : Promise.resolve(null)
      ]);
      if (m && m.ok && m.data) {
        const mem = Object.create(null);
        const gs = m.data.groups || {};
        Object.keys(gs).forEach(g => {
          if (normG(g) === 'TEMP') return;
          ((gs[g] && gs[g].symbols) || []).forEach(s => { const k = nk(s); (mem[k] || (mem[k] = [])).push(g); });
        });
        ATTR.mem = mem; ATTR.memOk = true;
      }
      if (p && p.ok && p.data) {
        const held = new Set();
        Object.keys(p.data).forEach(k => {
          if (String(k).startsWith('_')) return;
          const raw = (p.data[k] || {}).quantity;
          const q = parseFloat(String(raw === undefined || raw === null ? '' : raw).replace(/,/g, ''));
          if (!(Number.isFinite(q) && q === 0)) held.add(nk(k));
        });
        ATTR.held = held; ATTR.posOk = true;
      }
      scheduleInject(0);
    } finally { attrBusy = false; }
  }
  function markAttrDirty() {
    clearTimeout(attrDirtyTimer);
    attrDirtyTimer = setTimeout(refreshAttrs, 800);
  }
  window.addEventListener('ft-attr-dirty', markAttrDirty);     // wl_membership.js 回传成功后触发

  function groupsOf(sym) { return ATTR.mem[nk(sym)] || []; }
  const inAny = (gs, list) => gs.some(g => list.some(x => normG(x) === normG(g)));

  const isEarnFamily = (g) => /^EARNING\d*$/.test(normG(g));
  function symClass(sym) {
    const gs = groupsOf(sym);
    const inEarn = gs.some(isEarnFamily);
    if (PAGE === 'positions') {
      if (inAny(gs, COLOR_SELL)) return 'ft-sym-sell';
      if (inAny(gs, COLOR_BUY)) return 'ft-sym-buy';
      if (inEarn) return 'ft-sym-earn';
      return '';
    }
    if (PAGE === 'watchlist') {
      const held = ATTR.held.has(nk(sym));
      if (held && inEarn) return 'ft-sym-held-earn';
      if (held) return 'ft-sym-held';
      if (inEarn && !COLOR_CTX.onEarn) return 'ft-sym-earn';
      return '';
    }
    return '';
  }
  function attrTitle(sym) {
    const gs = groupsOf(sym);
    let t = `自选：${gs.length ? gs.join(' / ') : (ATTR.memOk ? '未加入' : '归属未同步')}`;
    if (PAGE === 'watchlist') t += `｜${ATTR.held.has(nk(sym)) ? '持仓中' : (ATTR.posOk ? '未持仓' : '持仓未知')}`;
    return t + '｜点击徽章看图';
  }
  function paintAnchor(anchor, sym, box) {
    const cls = (SYM_COLOR && sym) ? symClass(sym) : '';
    if (anchor.dataset.ftColor !== cls || (cls && !anchor.classList.contains(cls))) {
      SYM_CLS.forEach(c => anchor.classList.remove(c));
      if (cls) anchor.classList.add(cls);
      anchor.dataset.ftColor = cls;
    }
    if (box) {
      const t = SYM_COLOR ? attrTitle(sym) : '';
      if (box.title !== t) box.title = t;
    }
  }

  function injectTags() {
    const busy = automationBusy();            // 自动化进行中：不插入 DOM，只纠正颜色（行复用时防串色）
    if (PAGE === 'watchlist') {
      const api = window.__FT_WL_API__;
      COLOR_CTX.onEarn = !!(api && /^EARNING\d*$/.test(normG(api.groupName())));
    }
    document.querySelectorAll('[col-id="symbol"]').forEach((cell) => {
      if (cell.closest('.ag-header') || cell.closest('#ft-trade-layer')) return;
      const anchor =
        cell.querySelector('button[data-tooltip-trigger]') ||
        cell.querySelector('button') ||
        cell.querySelector('[data-ref="eValue"]');
      if (!anchor) return;

      const row = cell.closest('[row-id]');
      const symbol = (row && symbolFromRowId(row.getAttribute('row-id'))) || symbolFromCell(cell);
      if (!symbol) return;

      if (!busy) {
        anchor.dataset.ftSymbol = symbol;
        const existing = cell.querySelector('.ft-custom-tag-container');
        if (!existing || existing.dataset.ftSymbol !== symbol) {
          if (existing) existing.remove();
          anchor.insertAdjacentElement('afterend', buildTagContainer(symbol, getTagsForSymbol(symbol)));
        }
      }
      paintAnchor(anchor, symbol, cell.querySelector('.ft-custom-tag-container'));
    });

    if (busy) return;
    if (AUTO_POSITIONS && PAGE === 'positions') scrapeGridData();
    if (AUTO_ORDERS && PAGE === 'orders') scrapeOrderGrid();
  }

  /* ==================== 7. 调度 ==================== */
  let timer = null;
  function scheduleInject(delay = 80) {
    if (timer) return;
    timer = setTimeout(() => { timer = null; try { injectTags(); } catch (e) { log(e); } }, delay);
  }

  function isOurNode(node) {
    if (!node || node.nodeType !== 1) return false;
    return !!(
      (node.classList && node.classList.contains('ft-custom-tag-container')) ||
      node.id === 'ft-toast' || node.id === 'ft-wl-hud' || node.id === 'ft-trade-layer' ||
      (node.closest && (node.closest('#ft-wl-hud') || node.closest('#ft-trade-layer')))
    );
  }

  const observer = new MutationObserver((records) => {
    for (const r of records) {
      if (isOurNode(r.target)) continue;
      scheduleInject();
      return;
    }
  });
  observer.observe(document.documentElement, { childList: true, subtree: true });

  document.addEventListener('scroll', () => scheduleInject(20), true);
  window.addEventListener('resize', () => scheduleInject(100));
  setInterval(() => scheduleInject(0), 2000);

  /* 定期兜底同步：仅在对应开关打开时才动作 */
  setInterval(() => {
    if (automationBusy()) return;
    if (AUTO_POSITIONS && PAGE === 'positions') { scrapeGridData(); flushPositions(); }
    if (AUTO_ORDERS && PAGE === 'orders') { scrapeOrderGrid(); flushOrders(); }
  }, 30000);

  /* SPA 路由变化 → 重新判定页面 */
  let lastHref = location.href;
  setInterval(() => {
    if (location.href === lastHref) return;
    lastHref = location.href;
    PAGE = detectPage();
    log('路由变化 ->', location.pathname, 'PAGE =', PAGE);
    clearAllTags();
    scheduleInject(150);
    refreshAttrs();
  }, 800);

  /* ==================== 8. 与 popup 通信 ==================== */
  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    if (!msg || !msg.action) return;

    if (msg.action === 'refreshTags') { loadSettings(); sendResponse({ ok: true }); return; }

    /* ★ 后台自动导航用：判断页面是否已就绪 / 是否未登录 */
    if (msg.action === 'FT_PAGE_READY') {
      PAGE = detectPage();
      const pw = Array.from(document.querySelectorAll('input[type="password"]'))
        .some(el => el.offsetParent !== null);
      const rows = Array.from(document.querySelectorAll('[row-id]'))
        .filter(r => !r.closest('.ag-floating-top, .ag-floating-bottom')).length;
      const overlay = !!document.querySelector('.ag-overlay-no-rows-wrapper, .ag-overlay-no-rows-center');
      let looks = false, ready = false;
      if (PAGE === 'positions' || PAGE === 'orders' || PAGE === 'history') {
        looks = gridLooksLike(PAGE);
        ready = looks && (rows > 0 || overlay);
        if (PAGE === 'orders' && ordersPageEmpty()) { looks = true; ready = true; }   // ★ 空订单页也算就绪
      } else if (PAGE === 'watchlist') {
        const api = window.__FT_WL_API__;
        looks = !!(api && (document.querySelector('[role="grid"], .ag-root') || api.groupName()));
        ready = !!(looks && api.groupName() && (rows > 0 || (api.gridSaysEmpty && api.gridSaysEmpty())));
      }
      sendResponse({
        ok: true, page: PAGE || 'other', path: location.pathname,
        looks, ready, rows, empty: PAGE === 'orders' && ordersPageEmpty(),
        loggedOut: pw && !looks, busy: automationBusy()
      });
      return;
    }

    /* ★ G 键取数：读持仓页某一行（可滚动寻找） */
    if (msg.action === 'FT_POS_ROW') {
      (async () => {
        PAGE = detectPage();
        if (!canScrapePositions()) {
          sendResponse({ ok: false, hidden: document.hidden, error: `当前页面不是持仓页或表格未加载（PAGE=${PAGE}）` });
          return;
        }
        const sym = String(msg.symbol || '').trim().toUpperCase();
        const api = window.__FT_WL_API__;
        if (!api || !api.findRowQuote) { sendResponse({ ok: false, error: 'watchlist.js 未就绪' }); return; }
        if (msg.settle) await sleep(600);              // 刚切到前台，等表格把最新值渲染出来
        let q = await api.findRowQuote(sym, !!msg.scroll);
        if (q) {
          const t0 = Date.now();
          while (!/%/.test(q.change_pct || '') && Date.now() - t0 < 3000) {
            await sleep(250);
            q = api.rowQuote(sym) || q;
          }
        }
        if (!q) { sendResponse({ ok: true, found: false, hidden: document.hidden }); return; }
        const rec = scrapeOneRow(q.symbol) || {};
        const records = msg.all ? await collectPositionRows(!!msg.scroll) : null;
        sendResponse({ ok: true, found: true, hidden: document.hidden, symbol: q.symbol, quote: q, record: rec, records });
      })();
      return true;
    }

    if (msg.action === 'FT_STATUS') {
      sendResponse({
        ok: true,
        page: PAGE || 'other',
        path: location.pathname,
        autoPositions: AUTO_POSITIONS,
        autoOrders: AUTO_ORDERS,
        orderVerbose: ORDER_VERBOSE,
        canPositions: canScrapePositions(),
        canOrders: canScrapeOrders(),
        positions: Object.keys(positionCache).length,
        orders: Object.keys(orderCache).length
      });
      return;
    }

    if (msg.action === 'FT_DUMP') {
      sendResponse({ ok: true, count: Object.keys(positionCache).length, data: positionCache });
      return;
    }

    if (msg.action === 'FT_DUMP_ORDERS') {
      sendResponse({ ok: true, count: Object.keys(orderCache).length, data: orderCache });
      return;
    }

    if (msg.action === 'FT_SYNC_ALL') {
      fullScan().then(r => sendResponse({ ok: true, count: Object.keys(positionCache).length, server: r }))
        .catch(e => sendResponse({ ok: false, error: String(e) }));
      return true;
    }

    if (msg.action === 'FT_SCAN_ORDERS') {
      fullScanOrders().then(r => sendResponse({
        ok: true, empty: !!r.empty,
        count: r.empty ? 0 : Object.keys(orderCache).length,    // 空订单页不要把旧缓存数量带出去
        server: r
      })).catch(e => sendResponse({ ok: false, error: String(e) }));
      return true;
    }

    if (msg.action === 'FT_SCAN_HISTORY') {
      fullScanHistory(msg.extraDays).then(r => sendResponse(r))
        .catch(e => sendResponse({ ok: false, error: String(e) }));
      return true;
    }
  });

  setInterval(refreshAttrs, 20000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshAttrs(); });

  loadSettings();
  console.log(LOG_PREFIX, `Content Script v6 就绪（代码按分组/持仓着色）`);
})();