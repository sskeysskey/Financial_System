'use strict';
const PROTOCOL = 2;
const qs = new URLSearchParams(location.search);
const PORT = qs.get('port') || '8765';
const TOKEN = qs.get('token') || '';
const AUTO = qs.get('auto') === '1';
const BASE = `http://127.0.0.1:${PORT}`;
const VERSION = chrome.runtime.getManifest().version;
const INSTANCE = Math.random().toString(36).slice(2, 10);
const $ = (id) => document.getElementById(id);

const HEARTBEAT_MS = 10000;          // 心跳间隔（桥接 + 扩展后台看门狗都依赖它）
const CHROME_CALL_TIMEOUT_MS = 10000; // 单次 chrome.* 调用最长等待
const PROBE_TIMEOUT_MS = 6000;       // 单次页面探测最长等待（页面被冻结 / 渲染进程卡死时 executeScript 会永不返回）
const HUNG_REBUILD_AT = 3;           // 连续 N 次探测无响应 → 重建抓取窗口
const BRIDGE_RECOVER_MS = 180000;    // 与桥接通信失败后，最多等待它恢复的时长

let session = null, cfg = null, stopping = false, running = false, superseded = false;
let workerWinId = null, workerTabId = null;
const view = {
  instance: INSTANCE, running: false, done: false, port: PORT, token: TOKEN, auto: AUTO,
  status: '', current: '', summary: null, hb: Date.now(), workerWinId: null,
};

// ---------------- 计时（Worker，不受后台节流影响） ----------------
const timer = new Worker(chrome.runtime.getURL('timer_worker.js'));
let timerSeq = 0;
const timerWaiters = new Map();
timer.onmessage = (e) => { const f = timerWaiters.get(e.data); if (f) { timerWaiters.delete(e.data); f(); } };
function sleep(ms) {
  return new Promise((resolve) => { const id = ++timerSeq; timerWaiters.set(id, resolve); timer.postMessage({ id, ms: Math.max(0, ms | 0) }); });
}
async function sleepStoppable(ms, label) {
  const end = Date.now() + ms;
  while (!stopping && !superseded) {
    const left = end - Date.now();
    if (left <= 0) return true;
    if (label) setStatus(`${label}（剩余 ${Math.ceil(left / 1000)} 秒）`);
    await sleep(Math.min(1000, left));
  }
  return false;
}
class CallTimeout extends Error { }
function withTimeout(p, ms, label) {
  return Promise.race([Promise.resolve(p), sleep(ms).then(() => { throw new CallTimeout(`${label} 超时（${Math.round(ms / 1000)}s）`); })]);
}
const cc = (p, label, ms = CHROME_CALL_TIMEOUT_MS) => withTimeout(p, ms, label);

// ---------------- UI ----------------
function publish() {
  if (superseded) return;     // 已被新控制台接管：不再覆盖共享状态
  view.workerWinId = workerWinId;
  chrome.storage.session.set({ mwRun: { ...view, ts: Date.now() } }).catch(() => { });
}
function setStatus(s) { view.status = s; $('status').textContent = s; publish(); }
function log(msg, level = 'info') {
  const div = document.createElement('div');
  div.className = 'line ' + level;
  div.textContent = `[${new Date().toLocaleTimeString()}] ${msg}`;
  const box = $('log');
  box.prepend(div);
  while (box.childElementCount > 800) box.lastElementChild.remove();
  (level === 'err' ? console.error : console.log)(msg);
}
function renderSummary(s) {
  if (!s) return;
  view.summary = s;
  $('s-progress').textContent = `进度 ${s.done}/${s.total}`;
  $('s-ok').textContent = `成功 ${s.success}`;
  $('s-fail').textContent = `失败 ${s.failed}`;
  $('s-nf').textContent = `未找到 ${s.not_found}`;
  $('s-skip').textContent = `跳过 ${s.skipped}`;
  $('s-block').textContent = `封禁 ${s.hard_blocks}`;
  document.title = `MW ${s.done}/${s.total}`;
  publish();
}
function markSuperseded() {
  if (superseded) return;
  log('ℹ️ 已有新的控制台会话接管，本页停止', 'warn');
  $('status').textContent = 'ℹ️ 已被新的控制台接管，本页即将关闭';
  superseded = true;
}

// ---------------- 桥接通信 ----------------
class BridgeDown extends Error { constructor(msg, fatal = false) { super(msg); this.fatal = fatal; } }
async function api(path, body = {}, { timeoutMs = 20000, retries = 4 } = {}) {
  let lastErr;
  for (let i = 0; i <= retries; i++) {
    const ctrl = new AbortController();
    let settled = false;
    sleep(timeoutMs).then(() => { if (!settled) ctrl.abort(); });   // Worker 计时，后台页也能准时超时
    try {
      const resp = await fetch(BASE + path, {
        method: 'POST', cache: 'no-store', signal: ctrl.signal,
        headers: { 'Content-Type': 'application/json', 'X-MW-Token': TOKEN },
        body: JSON.stringify({ session, ...body }),
      });
      if (resp.status === 401 || resp.status === 403) throw new BridgeDown(`桥接拒绝访问（HTTP ${resp.status}），令牌不匹配，可能是旧的控制台页`, true);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const j = await resp.json();
      settled = true;
      return j;
    } catch (e) {
      settled = true;
      if (e instanceof BridgeDown) throw e;
      lastErr = e;
      if (i < retries) await sleep(1500 * (i + 1));
    }
  }
  throw new BridgeDown(`无法连接本地桥接程序 ${BASE}（MW_Bridge.py 已退出？）：${(lastErr && lastErr.message) || lastErr}`);
}
async function bridgeHealth() {
  const ctrl = new AbortController();
  let settled = false;
  sleep(4000).then(() => { if (!settled) ctrl.abort(); });
  try {
    const r = await fetch(`${BASE}/health`, { cache: 'no-store', signal: ctrl.signal });
    return r.ok ? await r.json() : null;
  } catch (e) { return null; } finally { settled = true; }
}
// 与桥接临时失联（例如数据库写入较慢）：等它恢复，而不是直接放弃整轮
async function waitBridgeBack() {
  const end = Date.now() + BRIDGE_RECOVER_MS;
  while (Date.now() < end && !stopping && !superseded) {
    setStatus(`⚠️ 与桥接程序通信失败，等待恢复（剩余 ${Math.ceil((end - Date.now()) / 1000)} 秒）`);
    const h = await bridgeHealth();
    if (h && h.app === 'mw_bridge') return !h.finished;
    await sleep(10000);
  }
  return false;
}
async function heartbeatLoop() {
  while (running && !superseded) {
    view.hb = Date.now();
    publish();
    if (session) {
      try {
        const r = await api('/api/ping', {}, { retries: 0, timeoutMs: 5000 });
        if (r && r.action === 'superseded') markSuperseded();
      } catch (e) { }
    }
    await sleep(HEARTBEAT_MS);
  }
}

// ---------------- 抓取窗口 ----------------
async function destroyWorker() {
  const id = workerWinId;
  workerWinId = workerTabId = null;
  if (id != null) { try { await cc(chrome.windows.remove(id), 'windows.remove'); } catch (e) { } }
  publish();
}
async function ensureWorkerTab() {
  if (workerTabId != null) {
    try { await cc(chrome.tabs.get(workerTabId), 'tabs.get'); return workerTabId; } catch (e) { workerTabId = null; }
  }
  if (workerWinId != null) await destroyWorker();
  const w = (cfg && cfg.window) || {};
  const win = await cc(chrome.windows.create({
    url: 'about:blank', focused: false, type: 'normal',
    left: w.left ?? 0, top: w.top ?? 25, width: w.width ?? 1366, height: w.height ?? 900,
  }), 'windows.create', 20000);
  workerWinId = win.id;
  workerTabId = win.tabs[0].id;
  chrome.tabs.update(workerTabId, { autoDiscardable: false }).catch(() => { });
  publish();
  log('🪟 已创建抓取窗口');
  return workerTabId;
}
async function focusWorker() {
  if (workerWinId == null) return;
  try { await cc(chrome.windows.update(workerWinId, { focused: true, state: 'normal' }), 'windows.update'); } catch (e) { }
  try { await cc(chrome.tabs.update(workerTabId, { active: true }), 'tabs.update'); } catch (e) { }
}
async function blank() {
  if (workerTabId == null) return;
  try {
    const t = await cc(chrome.tabs.get(workerTabId), 'tabs.get');
    if (t.url && t.url !== 'about:blank') await cc(chrome.tabs.update(workerTabId, { url: 'about:blank' }), 'tabs.update');
  } catch (e) { }
}
async function closeWorker() {
  if (cfg && cfg.keep_window && !superseded) return;
  await destroyWorker();
}
chrome.windows.onRemoved.addListener((id) => { if (id === workerWinId) { workerWinId = workerTabId = null; publish(); } });

// 上一个控制台（被冻结 / 崩溃 / 被关闭）遗留的抓取窗口
async function cleanupOrphanWorker() {
  try {
    const { mwRun } = await chrome.storage.session.get('mwRun');
    if (mwRun && mwRun.running && mwRun.instance && mwRun.instance !== INSTANCE && mwRun.workerWinId != null) {
      await cc(chrome.windows.remove(mwRun.workerWinId), 'windows.remove').catch(() => { });
      log('🧹 已关闭上一个控制台遗留的抓取窗口');
    }
  } catch (e) { }
}

// 返回 false 表示旧页面完全无响应（多半被浏览器冻结）
async function markStale(tabId) {
  try {
    await cc(chrome.scripting.executeScript({ target: { tabId }, injectImmediately: true, func: () => { window.__mwStalePage = true; } }), '标记旧页面', PROBE_TIMEOUT_MS);
    return true;
  } catch (e) { return !(e instanceof CallTimeout); }
}
async function probe(tabId, args) {
  try {
    await cc(chrome.scripting.executeScript({ target: { tabId }, files: ['mw_parse.js'], injectImmediately: true }), '注入解析脚本', PROBE_TIMEOUT_MS);
    const res = await cc(chrome.scripting.executeScript({
      target: { tabId }, args: [args], injectImmediately: true,
      func: (a) => (self.__mwProbe ? self.__mwProbe(a) : { state: 'transient' }),
    }), '执行解析', PROBE_TIMEOUT_MS);
    return (res && res[0] && res[0].result) || { state: 'transient' };
  } catch (e) {
    if (e instanceof CallTimeout) return { state: 'hung', error: e.message };
    const m = String((e && e.message) || e);
    if (/No tab with id|tab was closed/i.test(m)) return { state: 'tab_closed' };
    return { state: 'transient', error: m };
  }
}
async function navigate(url) {
  let tabId = await ensureWorkerTab();
  if (!(await markStale(tabId))) {
    log('⚠️ 抓取页无响应（可能被浏览器冻结），重建抓取窗口', 'warn');
    await destroyWorker();
    tabId = await ensureWorkerTab();
  }
  try { await cc(chrome.tabs.update(tabId, { url }), 'tabs.update'); }
  catch (e) {
    await destroyWorker();
    tabId = await ensureWorkerTab();
    await cc(chrome.tabs.update(tabId, { url }), 'tabs.update');
  }
  return tabId;
}

// ---------------- 单个任务：导航 + 等待 + 验证码处理 ----------------
async function runTask(task) {
  const tabId = await navigate(task.url);
  const args = { mode: task.mode, expectSeg: task.expect_seg, expectType: task.expect_type, maxRows: task.max_rows };
  const t0 = Date.now();
  const hardCap = t0 + task.wait_ms + task.manual_wait_ms + (cfg.slider_rounds || 0) * 150000 + 120000;
  let deadline = t0 + task.wait_ms;
  let seenCaptcha = false, reported = false, manual = false, rounds = 0, solvedAt = null, refreshed = false, hung = 0;

  while (true) {
    if (stopping) return { state: 'stopped' };
    if (superseded) return { state: 'superseded' };
    if (Date.now() > hardCap) return { state: 'timeout', error: '单个任务总耗时超过上限' };
    const r = await probe(tabId, args);
    const st = r.state;

    if (st === 'hung') {
      hung++;
      if (hung >= HUNG_REBUILD_AT || Date.now() > deadline) {
        log(`⚠️ [${task.symbol}] 抓取页连续 ${hung} 次无响应，重建抓取窗口后由桥接程序重试`, 'warn');
        await destroyWorker();
        return { state: 'stale', error: `抓取页无响应（${r.error}）` };
      }
      log(`⚠️ [${task.symbol}] 抓取页无响应（${r.error}），切到前台唤醒后重试`, 'warn');
      await focusWorker();
      continue;
    }
    hung = 0;

    if (st === 'tab_closed') { workerTabId = null; return { state: 'stale', error: '抓取窗口被关闭' }; }
    if (st === 'blocked') { await blank(); return { state: 'blocked', final_url: r.url }; }

    if (seenCaptcha && st !== 'captcha' && st !== 'transient' && st !== 'stale') {
      seenCaptcha = false;
      log('✅ 验证已通过，继续');
      api('/api/captcha', { phase: 'resolved' }, { retries: 0 }).catch(() => { });
      deadline = Math.max(deadline, Date.now() + task.wait_ms);
    }
    if (st === 'ready') return { state: 'ready', payload: r.payload, final_url: r.url, elapsed_ms: Date.now() - t0 };
    if (st === 'notfound' || st === 'mismatch' || st === 'wrong_symbol') {
      return { state: st, final_url: r.url, body_class: r.body_class };
    }

    if (st === 'captcha') {
      seenCaptcha = true;
      if (!reported) {
        reported = true;
        log(`🧩 [${task.symbol}] 出现滑块验证`, 'warn');
        await api('/api/captcha', { phase: 'detected' }, { retries: 1 }).catch(() => { });
      }
      if (solvedAt !== null) {
        const el = Date.now() - solvedAt;
        if (el >= 8000 && !refreshed) {
          refreshed = true;
          log('🔄 滑块已通过但页面未跳转，刷新一次');
          try { await cc(chrome.tabs.reload(tabId), 'tabs.reload'); } catch (e) { }
        } else if (el >= 15000) {
          log('⚠️ 刷新后仍为验证页，可能出现了新一轮验证', 'warn');
          solvedAt = null;
        }
      } else if (cfg.slider && !manual && rounds < cfg.slider_rounds) {
        rounds++;
        log(`🧩 自动拖拽滑块（第 ${rounds}/${cfg.slider_rounds} 轮）...`);
        await focusWorker();
        let res = 'failed';
        try { res = (await api('/api/captcha', { phase: 'solve' }, { timeoutMs: 120000, retries: 0 })).result || 'failed'; }
        catch (e) { res = 'failed'; }
        log(`   滑块结果: ${res}`);
        deadline = Date.now() + 20000;
        if (res === 'solved' || res === 'passed') { solvedAt = Date.now(); refreshed = false; }
        else if (['aborted', 'blocked', 'unavailable'].includes(res)) rounds = cfg.slider_rounds;
        else await sleep(1500);
        continue;
      } else if (!manual) {
        if (cfg.unattended) return { state: 'captcha_failed', final_url: r.url };
        manual = true;
        await focusWorker();
        log(`🙋 请在抓取窗口中手动完成验证（最多 ${Math.round(task.manual_wait_ms / 1000)} 秒）`, 'warn');
        api('/api/captcha', { phase: 'manual' }, { retries: 0 }).catch(() => { });
        deadline = Date.now() + task.manual_wait_ms;
      }
    }

    if (Date.now() > deadline) {
      if (st === 'captcha') return { state: 'captcha_timeout', final_url: r.url };
      if (st === 'stale' || st === 'transient') return { state: 'stale', final_url: r.url, error: '页面未完成跳转（超时）' };
      return { state: 'timeout', final_url: r.url, error: '等待数据超时' };
    }
    await sleep(st === 'captcha' ? 500 : 250);
  }
}

// ---------------- 主循环 ----------------
async function closeSelfLater(ms) {
  await sleep(ms);
  const me = await chrome.tabs.getCurrent().catch(() => null);
  if (me) chrome.tabs.remove(me.id).catch(() => { });
}
function finish(n) {
  view.done = true;
  if (n.aborted) { setStatus(`🛑 已终止：${n.reason || ''}`); log(`🛑 本轮终止：${n.reason || ''}`, 'warn'); }
  else { setStatus('🎉 全部完成'); log('🎉 全部完成'); }
  if (AUTO) { log('本页将在 15 秒后自动关闭'); closeSelfLater(15000); }
}

async function main() {
  $('ver').textContent = `v${VERSION} · 端口 ${PORT}`;
  chrome.tabs.getCurrent().then((me) => { if (me) chrome.tabs.update(me.id, { autoDiscardable: false }).catch(() => { }); }).catch(() => { });
  if (!TOKEN) { setStatus('缺少令牌：请运行 MW_Bridge.py，或在扩展弹窗中点击「开始」'); return; }

  await cleanupOrphanWorker();
  running = view.running = true;
  view.hb = Date.now();
  heartbeatLoop();
  try {
    const h = await api('/api/hello', { protocol: PROTOCOL, version: VERSION, ua: navigator.userAgent, instance: INSTANCE });
    if (!h.ok) throw new Error(h.error || 'hello 失败');
    session = h.session;
    cfg = h;
    log(`🔌 已连接桥接程序：待抓取 ${h.total} 个 | 目标交易日 ${h.last_valid_date || '-'} | `
      + `${h.unattended ? '无人值守' : '有人值守'} | 滑块自动${h.slider ? '开' : '关'}${h.dry_run ? ' | DRY-RUN' : ''}`);

    while (!superseded) {
      try {
        if (stopping) await api('/api/stop', {}).catch(() => { });
        const n = await api('/api/next', {});
        if (n.summary) renderSummary(n.summary);
        if (n.action === 'done') { finish(n); break; }
        if (n.action === 'superseded') { markSuperseded(); break; }
        if (n.action === 'wait') { await blank(); await sleepStoppable(n.ms, `🧊 ${n.reason}`); continue; }
        if (n.action !== 'task') { log(`未知指令：${JSON.stringify(n)}`, 'err'); await sleep(3000); continue; }

        view.current = `${n.symbol} [${n.group}]`;
        $('current').textContent = `[${n.index}/${n.total}] ${n.symbol} → ${n.label} [${n.group}]${n.reissued ? '（重新下发）' : ''}`;
        if (n.delay_ms > 0 && !(await sleepStoppable(n.delay_ms, '⏱️ 拟人间隔等待'))) continue;

        setStatus(`🌐 打开 ${n.url}`);
        let res;
        try { res = await runTask(n); }
        catch (e) { res = { state: 'error', error: String((e && e.message) || e) }; }
        if (res.state === 'superseded') break;
        res.task_id = n.task_id;
        if (res.state !== 'ready') log(`[${n.symbol}] ${res.state}${res.error ? '：' + res.error : ''}`, res.state === 'blocked' ? 'err' : 'warn');
        else log(`[${n.symbol}] 已取得数据（${res.elapsed_ms} ms）`);
        const ack = await api('/api/result', res);
        if (ack.summary) renderSummary(ack.summary);
        if (ack.action === 'superseded') { markSuperseded(); break; }
      } catch (e) {
        if (e instanceof BridgeDown && !e.fatal && !superseded) {
          log(`⚠️ ${e.message}`, 'warn');
          if (await waitBridgeBack()) { log('🔌 桥接程序已恢复响应，继续'); continue; }
        }
        throw e;
      }
    }
  } catch (e) {
    log(`❌ ${e.message || e}`, 'err');
    setStatus(`已中断：${e.message || e}`);
  } finally {
    running = view.running = false;
    view.done = true;
    publish();
    await closeWorker();
    if (superseded) closeSelfLater(3000);
  }
}

$('stop').addEventListener('click', () => { stopping = true; setStatus('正在停止…'); log('⛔ 用户点击停止', 'warn'); });
chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === 'mw_stop' && running) { stopping = true; setStatus('正在停止…'); log('⛔ 收到停止指令（弹窗）', 'warn'); }
});
// 不再使用 beforeunload 拦截关闭：它会妨碍扩展重启控制台；误关本页时扩展看门狗会在约 1~2 分钟内自动重开并续抓

main();