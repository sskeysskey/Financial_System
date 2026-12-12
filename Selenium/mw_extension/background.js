'use strict';
// 1) 接收桥接 /start 页面的触发 → 打开 / 复用 / 强制重启控制台 runner.html
// 2) 看门狗：控制台心跳中断（被浏览器冻结、渲染进程崩溃、被误关）时自动重启控制台，从当前进度继续
const RUNNER = chrome.runtime.getURL('runner.html');
const WATCHDOG = 'mw_watchdog';
const HB_STALE_MS = 75000;        // 控制台超过这么久没有心跳视为失联（控制台每 10 秒写一次心跳）
const HEALTHY_MS = 30000;         // 心跳在这么久之内视为健康
const RESTART_GRACE_MS = 60000;   // 刚(重)启动的控制台给它这么久去连接，期间不重复重启
const MAX_AUTO_RESTARTS = 6;      // 同一轮（同令牌）最多自动重启次数

const runnerUrl = (p) => `${RUNNER}?port=${encodeURIComponent(p.port)}&token=${encodeURIComponent(p.token)}&auto=${p.auto ? 1 : 0}`;
function tokenOf(url) { try { return new URL(url).searchParams.get('token') || ''; } catch (e) { return ''; } }
async function runnerTabs() {
  return (await chrome.tabs.query({})).filter((t) => (t.url || t.pendingUrl || '').startsWith(RUNNER));
}
async function getState() {
  const { mwRun, mwRunner } = await chrome.storage.session.get(['mwRun', 'mwRunner']);
  return { run: mwRun || null, runner: mwRunner || null };
}
async function sha256Hex(s) {
  const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(s));
  return Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, '0')).join('');
}
async function bridgeHealth(port) {
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(), 3000);
  try {
    const r = await fetch(`http://127.0.0.1:${port}/health`, { signal: ctrl.signal, cache: 'no-store' });
    return r.ok ? await r.json() : null;
  } catch (e) { return null; } finally { clearTimeout(t); }
}

// 关闭旧控制台与其抓取窗口，用同样参数新开一个控制台（直接 remove + create，不受页面 beforeunload 影响）
async function startRunner(p, { reason = '', windowId } = {}) {
  const { run, runner: prev } = await getState();
  for (const t of await runnerTabs()) await chrome.tabs.remove(t.id).catch(() => { });
  if (run && run.running && run.workerWinId != null) await chrome.windows.remove(run.workerWinId).catch(() => { });
  const same = !!(prev && prev.token === p.token);
  const restarts = same ? (prev.restarts || 0) + (reason ? 1 : 0) : 0;
  const params = { port: String(p.port), token: String(p.token), auto: !!p.auto };
  await chrome.storage.session.set({
    mwRunner: { ...params, startedAt: Date.now(), restarts, reason },
    mwRun: {
      running: true, done: false, hb: Date.now(), port: params.port, workerWinId: null, instance: null,
      status: reason ? `控制台自动重启中（${reason}）` : '控制台启动中',
      summary: same && run ? run.summary : null,
    },
  });
  const url = runnerUrl(params);
  try {
    await chrome.tabs.create(windowId != null ? { url, active: true, windowId } : { url, active: true });
  } catch (e) {
    try { await chrome.tabs.create({ url, active: true }); }
    catch (e2) { await chrome.windows.create({ url, focused: false, type: 'normal' }); }   // 没有任何普通窗口时
  }
  await chrome.alarms.create(WATCHDOG, { delayInMinutes: 0.5, periodInMinutes: 0.5 });
  if (reason) console.warn(`[MW] 控制台已重启（${reason}），本轮第 ${restarts} 次`);
}

async function openRunner(msg, senderTab) {
  const p = { port: String(msg.port), token: String(msg.token), auto: !!msg.auto };
  const windowId = senderTab ? senderTab.windowId : undefined;
  const existing = (await runnerTabs()).find((t) => tokenOf(t.url || t.pendingUrl) === p.token);
  if (existing) {
    const { run, runner } = await getState();
    const healthy = !!(run && run.running && Date.now() - (run.hb || 0) < HEALTHY_MS);
    const inGrace = !!(runner && runner.token === p.token && Date.now() - (runner.startedAt || 0) < RESTART_GRACE_MS);
    if ((healthy && !msg.force) || (msg.force && inGrace)) {
      await chrome.tabs.update(existing.id, { active: true }).catch(() => { });
      return;
    }
    return startRunner(p, { reason: msg.force ? '桥接程序检测到失联' : '', windowId });
  }
  return startRunner(p, { windowId });
}

async function watchdog() {
  const { run, runner } = await getState();
  if (!runner || !run || !run.running) { await chrome.alarms.clear(WATCHDOG); return; }
  const now = Date.now();
  const tabs = (await runnerTabs()).filter((t) => tokenOf(t.url || t.pendingUrl) === runner.token);
  if (tabs.length && now - (run.hb || 0) < HB_STALE_MS) return;
  if (now - (runner.startedAt || 0) < RESTART_GRACE_MS) return;

  const h = await bridgeHealth(runner.port);
  const sameBridge = !!(h && h.app === 'mw_bridge' && h.token_hash === (await sha256Hex(runner.token)).slice(0, 16));
  if (!sameBridge || h.finished) {
    // 桥接程序已退出 / 已换成新一轮 / 已结束：不再重启，做收尾
    if (run.workerWinId != null) await chrome.windows.remove(run.workerWinId).catch(() => { });
    await chrome.storage.session.set({ mwRun: { ...run, running: false, done: true, status: '桥接程序已退出或本轮已结束' } });
    await chrome.alarms.clear(WATCHDOG);
    return;
  }
  if ((runner.restarts || 0) >= MAX_AUTO_RESTARTS) {
    console.error(`[MW] 控制台已自动重启 ${runner.restarts} 次仍失联，看门狗停止（交由桥接程序处理）`);
    await chrome.alarms.clear(WATCHDOG);
    return;
  }
  await startRunner(runner, { reason: tabs.length ? '控制台心跳中断（可能被冻结或崩溃）' : '控制台页被关闭' });
}

chrome.alarms.onAlarm.addListener((a) => {
  if (a.name === WATCHDOG) watchdog().catch((e) => console.warn('[MW] watchdog error', e));
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg && msg.type === 'mw_trigger') {
    openRunner(msg, sender.tab)
      .then(() => {
        sendResponse({ ok: true });
        if (sender.tab) setTimeout(() => chrome.tabs.remove(sender.tab.id).catch(() => { }), 800);
      })
      .catch((e) => sendResponse({ ok: false, error: String(e) }));
    return true;
  }
  return false;
});