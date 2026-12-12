/* ============================================================================
 * Firstrade 桥接后台 v10.2
 *  ★ FT_RUN_ON_PAGE / FT_PEEK_PAGE / FT_COMBO（同 v10）
 *  ★ FT_POS_QUOTE：G 键取数 —— 读持仓页单行（隐藏标签页会短暂切过去再切回，不抢窗口焦点）
 *  ★ FT_WL_ENQUEUE：持仓页成交后「移出分组」排队给自选股页代理
 *  ★ 修复：migrateFlags 漏读 ftTradeMode → 每次启动都把下单模式重置为预演
 * ==========================================================================*/

const BRIDGE_BASE = 'http://127.0.0.1:18888';
const LOG = '[FT-BG]';
const FT_HOST = 'invest.firstrade.com';
const FT_ORIGIN = 'https://' + FT_HOST;

const PAGE_URL = {
  positions: FT_ORIGIN + '/app/positions',
  orders: FT_ORIGIN + '/app/order-status',
  watchlist: FT_ORIGIN + '/app/watchlist',
  history: FT_ORIGIN + '/app/history'
};
const PAGE_RE = {
  positions: /\/positions?(\/|$)/i,
  orders: /\/order-status/i,
  watchlist: /\/watchlist/i,
  history: /\/history(\/|$)/i
};
const PAGE_LABEL = { positions: '持仓页', orders: '订单页', watchlist: '自选股页', history: '账户记录页' };
const READY_TIMEOUT = 60000;
const WL_JOB_TIMEOUT = 90 * 60 * 1000;
const DEFAULT_GROUP = 'Earning';

const sleep = (ms) => new Promise(r => setTimeout(r, ms));
/* ==================== ★ 防休眠（chrome.power，任务期间常亮） ==================== */
const AWAKE_LEASE = 3 * 60 * 1000;        // 持有者超过 3 分钟没心跳即视为失效（防止崩溃后永久常亮）
const AWAKE_BEAT = 60 * 1000;             // 心跳间隔
const awakeHolders = new Map();           // key -> 最后心跳时间
let awakeOn = false;

// 启动时先释放一次，防止 service worker 被回收前遗留的 keep-awake
try { chrome.power.releaseKeepAwake(); } catch (e) { }

function awakeApply() {
  const want = awakeHolders.size > 0;
  try {
    if (want) chrome.power.requestKeepAwake('display');   // display = 阻止屏幕休眠/屏保，也阻止系统空闲睡眠
    else chrome.power.releaseKeepAwake();
  } catch (e) { console.warn(LOG, 'keep-awake 调用失败', e); }
  if (want !== awakeOn) {
    awakeOn = want;
    console.log(LOG, want ? '🔆 防休眠已开启' : '💤 防休眠已释放');
  }
}
function awakeSweep() {
  const now = Date.now();
  let changed = false;
  for (const [k, t] of awakeHolders) {
    if (now - t > AWAKE_LEASE) { awakeHolders.delete(k); changed = true; }
  }
  if (changed) awakeApply();
}
function awakeHold(key) {
  awakeHolders.set(key, Date.now());
  awakeSweep();
  awakeApply();
}
function awakeRelease(key) {
  awakeHolders.delete(key);
  awakeApply();
}
/* 包裹一段异步任务：开始时持有，期间定时心跳，结束（成功/失败）都释放 */
function withAwake(label, fn) {
  const key = 'bg:' + label + ':' + Date.now() + ':' + Math.random().toString(36).slice(2, 6);
  awakeHold(key);
  const hb = setInterval(() => awakeHold(key), AWAKE_BEAT);
  return Promise.resolve()
    .then(fn)
    .finally(() => { clearInterval(hb); awakeRelease(key); });
}
setInterval(awakeSweep, 30 * 1000);

async function jsonFetch(url, options) {
  const res = await fetch(url, options);
  const txt = await res.text();
  let data;
  try { data = JSON.parse(txt); } catch (e) { data = { raw: txt }; }
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${txt.slice(0, 200)}`);
  return data;
}
const postJson = (path, body) => jsonFetch(`${BRIDGE_BASE}${path}`, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {})
});

/* ==================== 页面识别 & 标签页工具 ==================== */
function pageOfUrl(url) {
  try {
    const u = new URL(url);
    if (u.hostname !== FT_HOST) return null;
    for (const k of Object.keys(PAGE_RE)) if (PAGE_RE[k].test(u.pathname)) return k;
    return 'other';
  } catch (e) { return null; }
}

function tabMsg(tabId, msg) {
  return new Promise((resolve) => {
    try {
      chrome.tabs.sendMessage(tabId, msg, (resp) => {
        if (chrome.runtime.lastError) {
          const m = chrome.runtime.lastError.message || '';
          resolve({ ok: false, error: m, noReceiver: /Receiving end|Could not establish/i.test(m) });
          return;
        }
        resolve(resp || { ok: false, error: '无响应' });
      });
    } catch (e) { resolve({ ok: false, error: String(e) }); }
  });
}

async function activeTab() {
  try {
    const [t] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    return t || null;
  } catch (e) { return null; }
}
async function ftTabs() {
  try { return await chrome.tabs.query({ url: FT_ORIGIN + '/*' }); } catch (e) { return []; }
}
const byRecent = (a, b) => (b.lastAccessed || 0) - (a.lastAccessed || 0);

async function findPageTab(page) {
  const cur = await activeTab();
  if (cur && pageOfUrl(cur.url) === page) return cur;
  const hits = (await ftTabs()).filter(t => pageOfUrl(t.url) === page).sort(byRecent);
  return hits[0] || null;
}

async function openPageTab(page, activate = true, focusWindow = true) {
  const cur = await activeTab();
  let tab = await findPageTab(page);
  let how = 'existing';
  if (!tab) {
    const pool = (await ftTabs())
      .filter(t => page === 'watchlist' || pageOfUrl(t.url) !== 'watchlist')
      .sort(byRecent);
    const nav = (cur && pool.find(t => t.id === cur.id)) || pool[0];
    if (nav) {
      tab = await chrome.tabs.update(nav.id, { url: PAGE_URL[page] });
      how = 'navigated';
    } else {
      tab = await chrome.tabs.create({ url: PAGE_URL[page], active: activate });
      how = 'created';
    }
  }
  if (activate) {
    try { await chrome.tabs.update(tab.id, { active: true }); } catch (e) { }
    if (focusWindow) { try { await chrome.windows.update(tab.windowId, { focused: true }); } catch (e) { } }
  }
  return { tab, how, originTabId: (cur && cur.id !== tab.id) ? cur.id : null };
}

async function waitPageReady(tabId, page, timeout) {
  const t0 = Date.now();
  let reloaded = false, looksSince = 0, mismatchSince = 0, noRecvSince = 0;
  while (Date.now() - t0 < timeout) {
    let tab;
    try { tab = await chrome.tabs.get(tabId); } catch (e) { return { ok: false, error: '目标标签页已被关闭' }; }
    if (tab.status === 'complete') {
      const pg = pageOfUrl(tab.url || '');
      if (pg !== page) {
        mismatchSince = mismatchSince || Date.now();
        if (Date.now() - mismatchSince > 8000) {
          return { ok: false, error: `页面停在 ${tab.url}，不是${PAGE_LABEL[page]}：Firstrade 可能未登录或会话已过期，请先登录后重试` };
        }
      } else {
        mismatchSince = 0;
        const r = await tabMsg(tabId, { action: 'FT_PAGE_READY', page });
        if (r && r.ok) {
          noRecvSince = 0;
          if (r.loggedOut) return { ok: false, error: '检测到登录框：Firstrade 未登录，请先登录后重试' };
          if (r.ready) return { ok: true, waited: Date.now() - t0 };
          if (r.looks) {
            looksSince = looksSince || Date.now();
            if (Date.now() - looksSince > 6000) return { ok: true, waited: Date.now() - t0, weak: true };
          } else looksSince = 0;
        } else if (r && r.noReceiver) {
          noRecvSince = noRecvSince || Date.now();
          if (!reloaded && Date.now() - noRecvSince > 3000) {
            reloaded = true; noRecvSince = 0;
            console.log(LOG, '页面脚本未注入，刷新标签页', tabId);
            try { await chrome.tabs.reload(tabId); } catch (e) { }
            await sleep(1500);
            continue;
          }
        }
      }
    }
    await sleep(600);
  }
  return { ok: false, error: `等待${PAGE_LABEL[page]}加载超时（${Math.round(timeout / 1000)}s），请检查网络或是否已登录` };
}

function keepAlive() {
  const h = setInterval(() => { try { chrome.runtime.getPlatformInfo(() => { }); } catch (e) { } }, 20000);
  return () => clearInterval(h);
}

function slimResp(resp) {
  if (!resp || typeof resp !== 'object') return resp || null;
  try { if (JSON.stringify(resp).length <= 60000) return resp; } catch (e) { }
  const out = {};
  Object.keys(resp).forEach(k => { if (!['data', 'list', 'clearList'].includes(k)) out[k] = resp[k]; });
  out._truncated = true;
  return out;
}

const setLastOp = (op) => chrome.storage.local.set({ ftLastOp: op });

async function execOnPage(opt) {
  const page = opt.page;
  const msg = opt.msg || {};
  if (!PAGE_URL[page]) return { ok: false, error: '未知页面: ' + page };
  try {
    const loc = await openPageTab(page, opt.activate !== false, opt.focusWindow !== false);
    console.log(LOG, `[${opt.kind || msg.action}] ${PAGE_LABEL[page]} → ${loc.how} tab=${loc.tab.id}`);
    const rd = await waitPageReady(loc.tab.id, page, opt.readyTimeout || READY_TIMEOUT);
    if (!rd.ok) return { ok: false, error: rd.error, how: loc.how, tabId: loc.tab.id, originTabId: loc.originTabId };
    await sleep(rd.waited > 1500 ? 900 : 250);
    const resp = await tabMsg(loc.tab.id, msg);
    return {
      ok: !!(resp && resp.ok), resp, how: loc.how, tabId: loc.tab.id, originTabId: loc.originTabId,
      error: (resp && !resp.ok) ? (resp.error || resp.message || '执行失败') : ''
    };
  } catch (e) {
    return { ok: false, error: String((e && e.message) || e) };
  }
}

async function restoreTab(origin) {
  if (!origin) return;
  const cfg = await chrome.storage.local.get(['ftWlRestoreTab']);
  if (cfg.ftWlRestoreTab === false) return;
  try {
    const t = await chrome.tabs.get(origin);
    await chrome.tabs.update(origin, { active: true });
    await chrome.windows.update(t.windowId, { focused: true });
  } catch (e) { }
}
/* 只切回标签，不抢 OS 窗口焦点（G 键取数用，避免 Chrome 盖住图表窗口） */
async function restoreTabQuiet(origin) {
  if (!origin) return;
  try { await chrome.tabs.update(origin, { active: true }); } catch (e) { }
}

async function runOnPage(opt) {
  const page = opt.page;
  const msg = opt.msg || {};
  const kind = opt.kind || msg.action || '';
  const label = opt.label || '';
  const stop = keepAlive();
  const id = Date.now() + '_' + Math.random().toString(36).slice(2, 6);
  await setLastOp({ id, kind, label, page, state: 'running', ts: Date.now() });
  let result;
  try { result = await execOnPage(Object.assign({}, opt, { kind })); }
  finally { stop(); }
  if (result.ok && opt.restore && result.originTabId) await restoreTab(result.originTabId);
  await setLastOp({
    id, kind, label, page, state: 'done', ts: Date.now(),
    ok: result.ok, error: result.error, how: result.how, resp: slimResp(result.resp)
  });
  return result;
}

async function peekPage(page, msg) {
  const tab = await findPageTab(page);
  if (!tab) return { ok: false, noTab: true, error: `尚未打开${PAGE_LABEL[page] || page}` };
  const r = await tabMsg(tab.id, msg || {});
  if (r && typeof r === 'object') r.tabId = tab.id;
  return r;
}

/* ==================== ★ G 键：读持仓页单行 ==================== */
async function posQuote(symbol) {
  const sym = String(symbol || '').trim().toUpperCase();
  if (!sym) return { ok: false, error: 'symbol 为空' };
  const stop = keepAlive();
  try {
    const tab = await findPageTab('positions');
    if (tab) {
      const r = await tabMsg(tab.id, { action: 'FT_POS_ROW', symbol: sym, scroll: false, all: true });
      // 只有页面处于可见状态时，表格数据才保证是最新的
      if (r && r.ok && r.found && !r.hidden) return Object.assign({ how: 'visible' }, r);
    }
    const ex = await execOnPage({
      page: 'positions', kind: 'pos_quote', activate: true, focusWindow: false, readyTimeout: 30000,
      msg: { action: 'FT_POS_ROW', symbol: sym, scroll: true, settle: true, all: true }
    });
    if (ex.originTabId) await restoreTabQuiet(ex.originTabId);
    if (!ex.resp || !ex.resp.ok) return { ok: false, error: ex.error || '持仓页读取失败' };
    return Object.assign({ how: ex.how }, ex.resp);
  } finally { stop(); }
}

/* ==================== ★ 排队远程增删（不激活/不跳转任何标签页） ==================== */
async function enqueueSymbolTask(task, symbol, group) {
  const path = task === 'add' ? '/wl_add' : '/wl_remove';
  const r = await postJson(path, { symbol, group, wait: 0, restore: true, activate: false });
  const tab = await findPageTab('watchlist');
  if (tab) tabMsg(tab.id, { action: 'FT_WAKE_UP' });
  return Object.assign({}, r, { watchlistTab: !!tab });
}

/* ==================== 组合任务 ==================== */
const fmtPos = (r) => `${r.count ?? '?'} 只` + (r.server && r.server.ok ? '，已覆盖写入本机' : '，写入本机失败');
const fmtOrd = (r) => {
  const d = (r.server && r.server.data) || {};
  return `${r.count ?? '?'} 笔` + (r.server && r.server.ok ? `，新增 ${d.added ?? '?'} / 累计 ${d.total ?? '?'}` : '，写入本机失败');
};
const PHASE_TXT = { idle: '收尾', group: '切换/删建分组', diff: '比对差集', clear: '删除中', add: '添加中', verify: '复核中' };

const HISTORY_EXTRA_DAYS = 0;    // 订单页为空时，改抓账户记录「最新交易日」，再往前多抓 N 天（0=仅最新一天，popup 里可改）
const HISTORY_ALWAYS = false;    // true = 订单页抓成功后也再补抓一次账户记录（有去重，安全）

const fmtHist = (r) => {
  const d = (r.server && r.server.data) || {};
  if (!r.count) return `账户记录里没有买卖记录（读到 ${r.rawRows ?? 0} 行，翻 ${r.pages ?? '?'} 页）`;
  const span = r.latest ? (r.cutoff && r.cutoff !== r.latest ? `${r.cutoff}~${r.latest}` : r.latest) : '?';
  return `最新交易日 ${span} 买卖 ${r.count} 笔（翻 ${r.pages} 页）` + (r.server && r.server.ok
    ? `，新增 ${d.added ?? '?'} / 已存在跳过 ${d.skipped ?? '?'} / 累计 ${d.total ?? '?'}` : '，写入本机失败') +
    (r.truncated ? `｜⚠ 可能没翻完（原因：${r.stopReason}）` : '');
};

/* ② 订单步骤：订单页抓到 0 笔 / 空页面 / 加载失败 → 自动改走 /app/history（只抓最新交易日） */
const ordersStep = (o) => ({
  page: 'orders', label: '② 抓取订单记录', msg: { action: 'FT_SCAN_ORDERS' }, fmt: fmtOrd,
  readyTimeout: 25000,        // ★ 有兜底页面，不必干等 60 秒
  attempts: 1,                // ★ 失败直接走兜底，不在订单页重试
  emptyCheck: r => !(r.count > 0),
  fallbackAlways: HISTORY_ALWAYS,
  fallback: {
    page: 'history', label: '改抓账户记录(history)',
    msg: { action: 'FT_SCAN_HISTORY', extraDays: o.historyDays ?? HISTORY_EXTRA_DAYS },
    fmt: fmtHist
  }
});

const fmtQuotes = (r) => r.empty
  ? (r.message || `分组「${r.group || '?'}」为空，已清空本机 JSON`)
  : `${r.count ?? '?'} 只（分组「${r.group || '?'}」）` + (r.server && r.server.ok ? '，已覆盖写入' : '，写入失败');

const COMBOS = {
  orders_smart: {
    label: '抓取订单记录（订单页为空时自动改抓账户记录）',
    steps: (o) => [ordersStep(o)]
  },
  combo_all: {
    label: '一键全流程（持仓 → 订单[空则账户记录] → 同步 Earning → 变更% → 清空非保留分组 → 分组归属）',
    steps: (o) => {
      const tg = o.targetGroup || DEFAULT_GROUP;
      return [
        { page: 'positions', label: '① 抓取全部持仓', msg: { action: 'FT_SYNC_ALL' }, fmt: fmtPos },
        ordersStep(o),
        {
          page: 'watchlist', label: `③ 一键同步「${tg}」系列分组`, waitJob: true,
          msg: { action: 'FT_WL_START', clearFirst: false, strictSync: o.strictSync !== false, targetGroup: tg, skipQuotes: true }
        },
        {
          page: 'watchlist', label: '④ 抓取 Earning 系列变更%', msg: { action: 'FT_WL_SCAN_QUOTES' }, fmt: fmtQuotes,
          check: r => !(r.empty && r.srcOk && r.srcCount > 0)
        },
        {
          page: 'watchlist', label: '⑤ 清空除 Earning 系列 / Wrong 外的分组', waitJob: true,
          msg: { action: 'FT_WL_CLEAR_GROUPS', keep: Array.isArray(o.keepExtra) ? o.keepExtra : [] },
          fmt: r => r.message || '无需清空'
        },
        { page: 'watchlist', label: '⑥ 扫描全部分组归属', msg: { action: 'FT_MEMBER_SCAN' }, fmt: r => r.message || 'OK' }
      ];
    }
  }
};

/* 续跑检查点是否仍有效（watchlist.js 写入 expires，finishJob 结束时删除） */
async function wlResumeActive() {
  const { ftWlFamilyResume: fr } = await chrome.storage.local.get(['ftWlFamilyResume']);
  return !!(fr && fr.expires > Date.now());
}

async function waitWlJob(tabId, onTick) {
  const t0 = Date.now();
  let idle = 0, last = null;
  await sleep(1200);
  while (Date.now() - t0 < WL_JOB_TIMEOUT) {
    const st = await tabMsg(tabId, { action: 'FT_WL_STATUS' });
    if (st && st.ok) {
      last = st;
      if (st.running || st.finishing) {
        idle = 0;
        if (onTick) { try { await onTick(st); } catch (e) { } }
      } else {
        const saved = ((await chrome.storage.local.get(['ftWlJob'])).ftWlJob) || {};
        if (saved.autoResume === true || await wlResumeActive()) idle = 0;
        else if (++idle >= 2) break;
      }
    }
    await sleep(1500);
  }
  if (!last) return { ok: false, msg: '无法读取自选股任务状态' };
  if (last.running || last.finishing) return { ok: false, msg: '等待任务结束超时' };
  /* ★ v10.2：任务被中止（含刷新续跑失败）→ 本步失败，交给 runCombo 重试 */
  if (last.fatal) {
    const gs = [];
    if ((last.famDeleted || []).length) gs.push(`删组 ${last.famDeleted.join('/')}`);
    if ((last.famCreated || []).length) gs.push(`建组 ${last.famCreated.join('/')}`);
    return {
      ok: false,
      msg: `任务中止：${last.fatal}｜已删除 ${last.cleared || 0}｜已新增 ${last.added || 0}` + (gs.length ? '｜' + gs.join('｜') : '')
    };
  }
  /* ★ 清空非保留分组任务（status 里带 multi） */
  if (last.multi && last.multi.length) {
    const cleared = last.cleared || 0;
    const fail = last.clearFailed || 0;
    let msg = `清空分组 ${last.multi.join('/')}｜删除 ${cleared}（失败 ${fail}）`;
    if (cleared === 0 && fail === 0) msg += '（各分组本就为空）';
    if (last.lastError) msg += `｜最后错误：${last.lastError}`;
    return { ok: fail === 0, msg };
  }
  const fails = (last.failed || 0) + (last.clearFailed || 0);
  const gDel = last.famDeleted || [], gNew = last.famCreated || [];
  const grpOps = gDel.length + gNew.length;
  const did = (last.cleared || 0) + (last.added || 0) + grpOps;      // ★ 删组/建组也算改动，避免误报「已一致」
  const ok = fails === 0 && !(last.lastError && did === 0 && last.lastError.indexOf('一致') < 0);
  let msg = `删除 ${last.cleared || 0}（失败 ${last.clearFailed || 0}）｜新增 ${last.added || 0}（失败 ${last.failed || 0}）`;
  if (grpOps) msg += `｜删组 ${gDel.join('/') || '-'}｜建组 ${gNew.join('/') || '-'}`;
  if (did === 0 && fails === 0 && !last.lastError) msg = '分组已与数据源一致，无需改动';
  if (last.lastError) msg += `｜最后错误：${last.lastError}`;
  return { ok, msg };
}

const STEP_ATTEMPTS = 2;        // ★ 每个步骤至少尝试两次
const STEP_RETRY_GAP = 3000;    // 重试前等待(ms)

async function reloadTabById(tabId) {
  if (!tabId) return;
  try { await chrome.tabs.reload(tabId); } catch (e) { }
  await sleep(2000);
}

/* 单个步骤（含重试）。订单页为空（emptyCheck 命中）时不重试，直接返回交给 fallback */
async function runStep(s, i, kind, waitTick, progress, isFirst) {
  let ok = false, text = '', empty = false, originTabId = null;
  const maxAttempts = s.attempts || STEP_ATTEMPTS;                     // ★ 新增

  for (let attempt = 1; attempt <= maxAttempts && !ok; attempt++) {    // ★ STEP_ATTEMPTS → maxAttempts
    if (attempt > 1) {
      await progress(i, `第 ${attempt} 次尝试`);
      await sleep(STEP_RETRY_GAP);
    }

    /* ① 已有续跑中的任务：直接接管等待 */
    if (s.waitJob && await wlResumeActive()) {
      const tab = await findPageTab('watchlist');
      if (!tab) { ok = false; text = '自选股页已关闭，无法接管续跑任务'; continue; }
      const w = await waitWlJob(tab.id, waitTick(i));
      ok = w.ok; text = w.msg;
      continue;
    }

    /* ② 正常执行 */
    const r = await execOnPage({ page: s.page, msg: s.msg, kind, readyTimeout: s.readyTimeout || READY_TIMEOUT });   // ★
    if (isFirst && attempt === 1) originTabId = r.originTabId || null;
    const tabId = r.tabId || null;

    /* ★ 页面能正常打开、但没有任何有效记录 → 不重试，交给 fallback */
    if (r.ok && s.emptyCheck && s.emptyCheck(r.resp || {})) {
      ok = false; empty = true; text = '页面内容为空（没有抓到有效记录）';
      break;
    }

    ok = !!r.ok;
    if (ok && r.resp && r.resp.server && r.resp.server.ok === false) ok = false;
    if (ok && s.check && !s.check(r.resp || {})) ok = false;
    text = r.ok ? (s.fmt ? s.fmt(r.resp || {}) : 'OK') : (r.error || '失败');

    if (r.ok && s.waitJob && !(r.resp && r.resp.started === false)) {
      const w = await waitWlJob(tabId, waitTick(i));
      ok = w.ok; text = w.msg;
    }

    /* ③ 只有「页面没响应」才刷新；业务失败不刷新 */
    if (!ok && attempt < maxAttempts) {                                // ★ STEP_ATTEMPTS → maxAttempts
      const pageDown = !r.resp || !!r.resp.noReceiver;
      text += `｜第 ${attempt} 次未通过，准备重试`;
      if (s.page === 'watchlist' && pageDown && tabId) await reloadTabById(tabId);
    }
  }
  return { ok, text, empty, originTabId };
}

async function runCombo(msg) {
  const kind = msg.combo;
  const C = COMBOS[kind];
  if (!C) return { ok: false, error: '未知组合任务：' + kind };
  const steps = C.steps(msg.opts || {});
  const id = Date.now() + '_' + Math.random().toString(36).slice(2, 6);
  const out = [];
  let origin = null;
  const stop = keepAlive();
  const progress = (i, extra) => setLastOp({
    id, kind, label: C.label, state: 'running', ts: Date.now(), steps: out.slice(),
    progress: `步骤 ${i + 1}/${steps.length}：${steps[i].label}${extra ? '｜' + extra : ''}`
  });
  const waitTick = (i) => (st) => progress(i,
    `${PHASE_TXT[st.phase] || st.phase}｜待删 ${st.toRemove}｜待加 ${st.toAdd}｜已删 ${st.cleared}｜已加 ${st.added}`);

  try {
    for (let i = 0; i < steps.length; i++) {
      const s = steps[i];
      const main = await runStep(s, i, kind, waitTick, progress, i === 0);
      if (i === 0) origin = main.originTabId;
      let ok = main.ok, text = main.text;

      /* ★ 主页面没成功（订单页为空 / 失败）→ 走备用页面 */
      if (s.fallback && (!main.ok || s.fallbackAlways)) {
        const f = s.fallback;
        await progress(i, (main.ok ? '补充：' : '订单页无有效内容，改走：') + f.label);
        const fb = await runStep(f, i, kind, waitTick, progress, false);
        ok = main.ok || fb.ok;
        text = `${main.text}｜${f.label}：${fb.text}`;
      }
      out.push({ label: s.label, ok, msg: text });
    }
  } finally { stop(); }

  const allOk = out.length === steps.length && out.every(x => x.ok);
  if (allOk && origin) await restoreTab(origin);
  const result = { ok: allOk, error: allOk ? '' : '部分步骤失败（见下方明细）', resp: { steps: out } };
  await setLastOp({ id, kind, label: C.label, state: 'done', ts: Date.now(), ok: allOk, error: result.error, resp: result.resp });
  return result;
}

/* ============================================================================
 * ★ v11：Ctrl+3 全自动（等待登录[含人工验证] → 一键全流程）
 *   触发：bridge 里有 pending 任务 + 任一 Firstrade 页面加载（ft_auto.js 询问）
 * ==========================================================================*/
const AUTO_LOGIN_TIMEOUT = 15 * 60 * 1000;   // 等登录（含手动验证）最长 15 分钟
const AUTO_BEAT_MS = 4000;
const AUTO_KNOWN_PAGES = ['positions', 'orders', 'watchlist', 'history'];
let autoRun = null;        // { id, tabId, state, detail, steps, loginTried, comboStart }
let autoNegUntil = 0;

async function autoPostState() {
  if (!autoRun) return;
  try {
    await postJson('/auto_state', {
      id: autoRun.id, state: autoRun.state, detail: autoRun.detail || '', steps: autoRun.steps || []
    });
  } catch (e) { }
}
function autoSet(state, detail) {
  if (!autoRun) return Promise.resolve();
  autoRun.state = state;
  if (detail !== undefined) autoRun.detail = detail;
  return autoPostState();
}
async function autoFinish(ok, detail, steps) {
  if (!autoRun) return;
  autoRun.state = ok ? 'done' : 'failed';
  autoRun.detail = detail || '';
  if (steps) autoRun.steps = steps;
  try {
    await postJson('/auto_state', {
      id: autoRun.id, state: autoRun.state, detail: autoRun.detail, steps: autoRun.steps || [], ok: !!ok
    });
  } catch (e) { }
  console.log(LOG, ok ? '✅ 自动流程完成' : '❌ 自动流程失败', detail);
}

/* 心跳：让 bridge/终端脚本看到进度；running 阶段把 combo 的进度带过去 */
async function autoBeat() {
  if (!autoRun) return;
  if (autoRun.state === 'running' && autoRun.comboStart) {
    try {
      const { ftLastOp: op } = await chrome.storage.local.get(['ftLastOp']);
      if (op && op.kind === 'combo_all' && op.ts >= autoRun.comboStart) {
        if (op.state === 'running' && op.progress) autoRun.detail = op.progress;
        autoRun.steps = (op.steps || (op.resp && op.resp.steps) || [])
          .map(s => `${s.ok ? '✅' : '❌'} ${s.label}：${s.msg || ''}`);
      }
    } catch (e) { }
  }
  await autoPostState();
}

async function autoComboOpts() {
  const s = await chrome.storage.local.get(['ftWlStrictSync', 'ftWlTargetGroup', 'ftWlKeepExtra', 'ftHistExtra']);
  let tg = String(s.ftWlTargetGroup || '').trim();
  if (!tg || tg.toUpperCase() === 'ALL') tg = DEFAULT_GROUP;
  const h = parseInt(s.ftHistExtra, 10);
  return {
    strictSync: s.ftWlStrictSync !== false,
    targetGroup: tg,
    keepExtra: String(s.ftWlKeepExtra || '').split(/[,，;；\s]+/).map(x => x.trim()).filter(Boolean),
    historyDays: Number.isFinite(h) ? Math.max(0, Math.min(10, h)) : 0
  };
}

async function autoWaitLoggedIn() {
  const t0 = Date.now();
  let okSince = 0;
  while (Date.now() - t0 < AUTO_LOGIN_TIMEOUT) {
    let tab = null;
    try { tab = autoRun.tabId ? await chrome.tabs.get(autoRun.tabId) : null; } catch (e) { tab = null; }
    if (!tab) {                                   // 原标签页被关了 → 改盯最近用过的 Firstrade 标签页
      tab = (await ftTabs()).sort(byRecent)[0] || null;
      if (tab) autoRun.tabId = tab.id;
    }
    if (tab && tab.status === 'complete' && AUTO_KNOWN_PAGES.includes(pageOfUrl(tab.url || ''))) {
      okSince = okSince || Date.now();
      if (Date.now() - okSince > 1500) return { ok: true };
    } else okSince = 0;
    await sleep(800);
  }
  return { ok: false, error: `等待登录超时（${Math.round(AUTO_LOGIN_TIMEOUT / 60000)} 分钟），未进入 Firstrade 已登录页面` };
}

async function autoFlow() {
  const lg = await autoWaitLoggedIn();
  if (!lg.ok) return autoFinish(false, lg.error);
  await autoSet('running', '已登录，准备启动一键全流程…');
  await sleep(2000);
  autoRun.comboStart = Date.now();
  const opts = await autoComboOpts();
  const r = await runCombo({ combo: 'combo_all', opts });
  const steps = ((r.resp && r.resp.steps) || []).map(s => `${s.ok ? '✅' : '❌'} ${s.label}：${s.msg || ''}`);
  return autoFinish(!!r.ok, r.ok ? '一键全流程全部完成' : (r.error || '部分步骤失败'), steps);
}

function startAutoRun() {
  const hb = setInterval(autoBeat, AUTO_BEAT_MS);
  const stop = keepAlive();
  withAwake('auto', async () => {
    try { await autoFlow(); }
    catch (e) { await autoFinish(false, '自动流程异常：' + String((e && e.message) || e)); }
  }).finally(() => { clearInterval(hb); stop(); autoRun = null; });
}

/* ft_auto.js 询问：有没有自动任务？（pending 则原子接管） */
async function autoCheck(tabId) {
  if (autoRun) return { active: true, id: autoRun.id };
  if (Date.now() < autoNegUntil) return { active: false };
  let st = null;
  try { st = await jsonFetch(`${BRIDGE_BASE}/auto_status`, { method: 'GET' }); }
  catch (e) { autoNegUntil = Date.now() + 5000; return { active: false }; }
  if (autoRun) return { active: true, id: autoRun.id };
  if (!st || st.state !== 'pending') { autoNegUntil = Date.now() + 3000; return { active: false }; }
  let c = null;
  try { c = await postJson('/auto_claim', { id: st.id }); } catch (e) { return { active: false }; }
  if (autoRun) return { active: true, id: autoRun.id };     // 并发：被别的标签页先接管了
  if (!c || !c.claimed) return { active: false };
  autoRun = {
    id: st.id, tabId: tabId || null, state: 'login', detail: '浏览器已接管，等待登录…',
    steps: [], loginTried: false, comboStart: 0
  };
  console.log(LOG, '接管自动任务', st.id);
  startAutoRun();
  return { active: true, id: st.id };
}

/* ft_auto.js 申请登录凭据：整个任务只发放 1 次（防锁号） */
async function autoLoginLease() {
  if (!autoRun) return { ok: false, reason: 'inactive' };
  const c = await chrome.storage.local.get(['ftAutoUser', 'ftAutoPass']);
  if (!autoRun) return { ok: false, reason: 'inactive' };
  if (autoRun.loginTried) return { ok: false, reason: 'tried' };
  const user = String(c.ftAutoUser || '').trim(), pass = String(c.ftAutoPass || '');
  if (!user || !pass) return { ok: false, reason: 'nocred' };
  autoRun.loginTried = true;
  return { ok: true, user, pass };
}

/* ==================== 桥接 API ==================== */
async function syncPositions(positions, overwrite = false) {
  if (!positions || (!Object.keys(positions).length && !overwrite)) return { status: 'skip', reason: 'empty' };
  return postJson('/sync_positions', { positions: positions || {}, overwrite: !!overwrite });
}
async function syncOrders(orders, verbose = false) {
  if (!orders || !Object.keys(orders).length) return { status: 'skip', reason: 'empty' };
  return postJson('/sync_orders', { orders, verbose: !!verbose });
}
const compactOrders = (verbose = false) => postJson('/compact_orders', { verbose: !!verbose });
const syncHistory = (records) => (!records || !records.length)
  ? Promise.resolve({ status: 'skip', reason: 'empty' })
  : postJson('/sync_history_orders', { records });
async function syncWatchlist(quotes, overwrite = true, group = '', groups = null) {
  if (!quotes || (!Object.keys(quotes).length && !overwrite)) return { status: 'skip', reason: 'empty' };
  return postJson('/sync_watchlist', { quotes: quotes || {}, overwrite: !!overwrite, group: group || '', groups: groups || null });
}
const plotWithPositions = (symbol, positions) => postJson('/plot', { symbol, positions: positions || {} });
const ping = () => jsonFetch(`${BRIDGE_BASE}/ping`, { method: 'GET' });
const fetchServerPositions = () => jsonFetch(`${BRIDGE_BASE}/positions`, { method: 'GET' });
const fetchServerOrders = () => jsonFetch(`${BRIDGE_BASE}/orders`, { method: 'GET' });
const fetchServerWatchlist = () => jsonFetch(`${BRIDGE_BASE}/watchlist`, { method: 'GET' });
const fetchSectors = () => jsonFetch(`${BRIDGE_BASE}/sectors_all`, { method: 'GET' });

async function fetchWlSource(src, back, ahead) {
  const q = new URLSearchParams();
  q.set('src', src || 'earnings');
  if (back !== undefined && back !== null && back !== '') q.set('back', String(back));
  if (ahead !== undefined && ahead !== null && ahead !== '') q.set('ahead', String(ahead));
  q.set('fallback', '0');
  return jsonFetch(`${BRIDGE_BASE}/wl_source?${q.toString()}`, { method: 'GET' });
}
const fetchWlTasks = (max, vis) => jsonFetch(`${BRIDGE_BASE}/wl_tasks?max=${max || 3}&vis=${vis ? 1 : 0}`, { method: 'GET' });
const postWlTaskResult = (p) => postJson('/wl_task_result', p);
const fetchWlGroups = () => jsonFetch(`${BRIDGE_BASE}/wl_groups`, { method: 'GET' });
const postMembership = (p) => postJson('/wl_membership', p);
const postMembershipEvent = (p) => postJson('/wl_membership_event', p);
const fetchMembership = () => jsonFetch(`${BRIDGE_BASE}/wl_membership`, { method: 'GET' });
const postTradeLog = (p) => postJson('/trade_log', p);

/* ==================== 开关迁移与默认值 ==================== */
function migrateFlags() {
  chrome.storage.local.get(
    ['ftAutoScrape', 'ftAutoPositions', 'ftAutoOrders', 'ftAutoWatchlist',
      'ftOrderVerbose', 'ftWlSource', 'ftWlBack', 'ftWlAhead', 'ftWlGroupCap',
      'ftWlAgent', 'ftWlRestoreGroup', 'ftWlRestoreTab', 'ftSymColor',
      'ftWlTargetGroup', 'ftWlStrictSync', 'ftWlMemberPassive', 'ftWlGroupRebuild',
      'ftTradeEnabled', 'ftTradeMode', 'ftTradeRemoveAfter', 'ftTradePresets'],     // ★ 补上 ftTradeMode
    (res) => {
      const patch = {};
      if (res.ftAutoPositions === undefined) patch.ftAutoPositions = res.ftAutoScrape === true;
      if (res.ftAutoOrders === undefined) patch.ftAutoOrders = res.ftAutoScrape === true;
      if (res.ftAutoWatchlist === undefined) patch.ftAutoWatchlist = false;
      if (res.ftOrderVerbose === undefined) patch.ftOrderVerbose = false;
      if (res.ftWlSource === undefined) patch.ftWlSource = 'earnings';
      if (res.ftWlBack === undefined) patch.ftWlBack = 1;
      if (res.ftWlAhead === undefined) patch.ftWlAhead = 0;
      if (res.ftWlAgent === undefined) patch.ftWlAgent = true;
      if (!(parseInt(res.ftWlGroupCap, 10) > 0)) patch.ftWlGroupCap = 35;
      const tg = String(res.ftWlTargetGroup || '').trim();
      if (!tg || tg.toUpperCase() === 'ALL') patch.ftWlTargetGroup = DEFAULT_GROUP;
      if (res.ftWlStrictSync === undefined) patch.ftWlStrictSync = true;
      if (res.ftWlGroupRebuild === undefined) patch.ftWlGroupRebuild = true;
      if (res.ftWlRestoreGroup === undefined) patch.ftWlRestoreGroup = true;
      if (res.ftWlRestoreTab === undefined) patch.ftWlRestoreTab = true;
      if (res.ftWlMemberPassive === undefined) patch.ftWlMemberPassive = true;
      if (res.ftTradeEnabled === undefined) patch.ftTradeEnabled = true;
      if (!['dry', 'confirm', 'live'].includes(res.ftTradeMode)) patch.ftTradeMode = 'dry';
      if (res.ftTradeRemoveAfter === undefined) patch.ftTradeRemoveAfter = true;
      if (!Array.isArray(res.ftTradePresets) || !res.ftTradePresets.length) patch.ftTradePresets = [1000, 2000, 3000];
      if (res.ftSymColor === undefined) patch.ftSymColor = true;
      if (Object.keys(patch).length) {
        chrome.storage.local.set(patch, () => {
          chrome.storage.local.remove('ftAutoScrape');
          console.log(LOG, '默认值/开关已初始化:', patch);
        });
      }
    });
}
chrome.runtime.onInstalled.addListener(migrateFlags);
chrome.runtime.onStartup.addListener(migrateFlags);

/* ==================== 消息分发 ==================== */
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || !msg.action) return;
  const done = (p) => {
    p.then((data) => sendResponse({ ok: true, data }))
      .catch((err) => sendResponse({ ok: false, error: String(err && err.message ? err.message : err) }));
    return true;
  };
  const direct = (p) => {
    p.then((r) => sendResponse(r))
      .catch((err) => sendResponse({ ok: false, error: String(err && err.message ? err.message : err) }));
    return true;
  };

  switch (msg.action) {
    case 'FT_SYNC': return done(syncPositions(msg.payload, msg.overwrite));
    case 'FT_SYNC_ORDERS': return done(syncOrders(msg.payload, msg.verbose));
    case 'FT_COMPACT_ORDERS': return done(compactOrders(msg.verbose));
    case 'FT_SYNC_WATCHLIST': return done(syncWatchlist(msg.payload, msg.overwrite, msg.group, msg.groups));
    case 'FT_PLOT': return done(plotWithPositions(msg.symbol, msg.payload));
    case 'FT_PING': return done(ping());
    case 'FT_SERVER_POSITIONS': return done(fetchServerPositions());
    case 'FT_SERVER_ORDERS': return done(fetchServerOrders());
    case 'FT_SERVER_WATCHLIST': return done(fetchServerWatchlist());
    case 'FT_SECTORS': return done(fetchSectors());
    case 'FT_WL_SOURCE': return done(fetchWlSource(msg.src, msg.back, msg.ahead));
    case 'FT_WL_TASKS': return done(fetchWlTasks(msg.max, msg.vis));
    case 'FT_WL_TASK_RESULT': return done(postWlTaskResult(msg.payload));
    case 'FT_WL_GROUPS': return done(fetchWlGroups());
    case 'FT_WL_MEMBERSHIP': return done(postMembership(msg.payload));
    case 'FT_WL_MEMBERSHIP_EVENT': return done(postMembershipEvent(msg.payload));
    case 'FT_SERVER_MEMBERSHIP': return done(fetchMembership());
    case 'FT_TRADE_LOG': return done(postTradeLog(msg.payload));
    case 'FT_WL_ENQUEUE': return done(enqueueSymbolTask(msg.task, msg.symbol, msg.group));
    case 'FT_SYNC_HISTORY': return done(syncHistory(msg.payload));

    case 'FT_POS_QUOTE': return direct(withAwake('posq', () => posQuote(msg.symbol)));
    case 'FT_RUN_ON_PAGE': return direct(withAwake('run', () => runOnPage(msg)));
    case 'FT_PEEK_PAGE': return direct(peekPage(msg.page, msg.msg));
    case 'FT_COMBO': return direct(withAwake('combo', () => runCombo(msg)));
    case 'FT_ENSURE_WATCHLIST_TAB':
      return done(openPageTab('watchlist', true).then(r => ({ tabId: r.tab.id, status: r.how })));
    case 'FT_AUTO_CHECK': return direct(autoCheck(sender && sender.tab ? sender.tab.id : null));
    case 'FT_AUTO_LOGIN_LEASE': return direct(autoLoginLease());
    case 'FT_AUTO_REPORT':
      if (autoRun && autoRun.state !== 'running') {
        autoRun.state = msg.kind === 'manual' ? 'need_manual' : 'login';
        autoRun.detail = String(msg.detail || '');
        autoPostState();
      }
      sendResponse({ ok: true });
      return;
    case 'FT_RESTORE_TAB':
      sendResponse({ ok: true });
      return;
    case 'FT_AWAKE': {
      const tid = sender && sender.tab ? sender.tab.id : 'x';
      const key = 'tab:' + tid + ':' + (msg.id || 'content');
      if (msg.on) awakeHold(key); else awakeRelease(key);
      sendResponse({ ok: true, holders: awakeHolders.size });
      return;
    }
    default: return;
  }
});

/* 页面关闭时，释放它持有的防休眠 */
chrome.tabs.onRemoved.addListener((tabId) => {
  let changed = false;
  for (const k of [...awakeHolders.keys()]) {
    if (k.startsWith('tab:' + tabId + ':')) { awakeHolders.delete(k); changed = true; }
  }
  if (changed) awakeApply();
});

console.log(LOG, 'service worker 就绪 (v10.2：持仓页交易 / 按股数下单 / G 键取变更%)');