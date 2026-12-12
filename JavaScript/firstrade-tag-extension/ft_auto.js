/* ============================================================================
 * ft_auto.js v1 —— 登录页自动填充（仅当 Ctrl+3 任务进行中才动作）
 *  - 每次页面加载先问 background：有没有待接管/进行中的自动任务
 *  - 只在登录表单出现时填充，且整个任务只提交 1 次（防锁号）
 *  - 图形验证 / 短信邮件验证 / 登录报错 / 超时未跳转 → 上报「需要人工」，然后什么都不再动
 * ==========================================================================*/
(() => {
  if (window.__FT_AUTO_V1__) return;
  window.__FT_AUTO_V1__ = true;

  const LOG = '[FT-AUTO]';
  const MAX_LIFE = 20 * 60 * 1000;
  const VERIFY_RE = /验证码|驗證碼|安全码|二次验证|双重验证|短信|簡訊|verification code|security code|one[- ]time|passcode|\bOTP\b|two[- ]factor|\b2FA\b|\bMFA\b|text message|check your (e-?mail|phone)/i;

  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const bg = (msg) => new Promise((resolve) => {
    try {
      chrome.runtime.sendMessage(msg, (r) => {
        if (chrome.runtime.lastError) resolve(null); else resolve(r || null);
      });
    } catch (e) { resolve(null); }
  });

  const isShown = (el) => {
    if (!el) return false;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const isApp = () => /^\/app(\/|$)/i.test(location.pathname || '');

  const userEl = () => document.querySelector('input[name="username"]');
  const passEl = () => document.querySelector('input#password, input[type="password"][name="password"]');
  const btnEl = () => document.getElementById('loginButton') || document.querySelector('form button[type="submit"]');
  const loginFormShown = () => isShown(userEl()) && isShown(passEl()) && !!btnEl();

  function errText() {
    const m = document.getElementById('message-container');
    return (m && isShown(m)) ? (m.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 80) : '';
  }

  /* hCaptcha（invisible）一旦要出题，会出现一个可见的 challenge iframe */
  function captchaShown() {
    return Array.from(document.querySelectorAll('iframe')).some((f) => {
      const tag = (f.src || '') + ' ' + (f.title || '');
      if (!/hcaptcha/i.test(tag) || !/challenge/i.test(tag)) return false;
      const st = getComputedStyle(f);
      if (st.display === 'none' || st.visibility === 'hidden') return false;
      const r = f.getBoundingClientRect();
      return r.width > 150 && r.height > 150;
    });
  }

  function setVal(el, v) {
    const d = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
    el.focus();
    if (d && d.set) d.set.call(el, v); else el.value = v;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  }

  let active = false, lastAsk = 0, handled = false, submittedAt = 0, lastReport = '';

  const report = (kind, detail) => {
    const k = kind + '|' + detail;
    if (k === lastReport) return;
    lastReport = k;
    console.log(LOG, kind, detail);
    bg({ action: 'FT_AUTO_REPORT', kind, detail });
  };

  async function ask() {
    lastAsk = Date.now();
    const r = await bg({ action: 'FT_AUTO_CHECK' });
    active = !!(r && r.active);
  }

  async function doLogin() {
    handled = true;
    const lease = await bg({ action: 'FT_AUTO_LOGIN_LEASE' });
    if (!lease || !lease.ok) {
      if (lease && lease.reason === 'nocred') {
        report('manual', '未配置账号密码（插件弹窗 ⑦ 里保存），请手动登录');
      } else if (lease && lease.reason === 'tried') {
        await sleep(15000);                 // 可能是另一个标签页正在提交，等一会儿再判断
        if (loginFormShown()) {
          const e = errText();
          report('manual', '自动登录已尝试过 1 次' + (e ? `（页面提示：${e}）` : '') + '，为防锁号不再重试，请手动处理');
        }
      }
      return;
    }
    const u = userEl(), p = passEl(), b = btnEl();
    report('login', '正在自动填写账号密码…');
    setVal(u, lease.user); await sleep(250);
    setVal(p, lease.pass); await sleep(400);
    if (u.value !== lease.user || p.value !== lease.pass) {
      report('manual', '账号密码填入失败，请手动登录');
      return;
    }
    /* 等 hCaptcha 初始化：它会给按钮写上 data-hcaptcha-widget-id */
    const t0 = Date.now();
    while (!b.hasAttribute('data-hcaptcha-widget-id') && Date.now() - t0 < 8000) await sleep(200);
    await sleep(500 + Math.random() * 500);
    submittedAt = Date.now();
    report('login', '已点击登入，等待结果…');
    b.click();
  }

  function watch() {
    if (!submittedAt) return;
    const e = errText();
    if (e) return report('manual', `登录页提示：${e}。不会自动重试，请手动处理`);
    if (captchaShown()) return report('manual', '出现图形验证，请手动完成');
    if (!loginFormShown() && !isApp()) {
      const txt = document.body ? (document.body.innerText || '').slice(0, 4000) : '';
      if (VERIFY_RE.test(txt)) return report('manual', '出现短信/邮件验证，请手动完成');
    }
    if (Date.now() - submittedAt > 25000) report('manual', '点击登入 25 秒仍未跳转，可能在等人工验证，请查看浏览器');
  }

  (async () => {
    await ask();
    const t0 = Date.now();
    while (Date.now() - t0 < MAX_LIFE) {
      await sleep(1000);
      const form = loginFormShown();
      if (!active) {
        if (form && Date.now() - lastAsk > 4000) await ask();
        if (!active) continue;
      }
      if (form && !handled) await doLogin();
      watch();
    }
  })();

  console.log(LOG, 'ft_auto.js v1 就绪');
})();