// Generic persistent Playwright browser session runner for Muse tools.
const fs = require('node:fs');
const { setTimeout: delay } = require('node:timers/promises');

const config = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const { chromium } = require(config.driver);

async function snapshot(page) {
  return page.evaluate(() => {
    const finalUrl = location.href;
    const title = (document.title || '').trim();
    const rawText = (document.body && document.body.innerText) ? document.body.innerText : '';
    const text = rawText.replace(/\n{3,}/g, '\n\n').trim().slice(0, 12000);

    const visible = el => {
      if (!el) return false;
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    };

    const links = [];
    const seen = new Set();
    for (const a of document.querySelectorAll('a[href]')) {
      if (!visible(a)) continue;
      const href = a.href || '';
      if (!href.startsWith('http://') && !href.startsWith('https://')) continue;
      const label = (a.innerText || a.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ').slice(0, 140);
      if (!label || seen.has(href)) continue;
      seen.add(href);
      links.push({ text: label, href });
      if (links.length >= 25) break;
    }

    const path = location.pathname.toLowerCase();
    const loginPath = /\/(login|signin|sign-in|i\/flow\/login|passport|auth)(\/|$)/.test(path);
    const loginWords = /(sign in to x|log in to x|join x today|create account|sign in|log in|continue with (google|apple|phone)|email or username|phone, email, or username|happening now|扫码登录|请先登录|登录后查看|立即登录|注册或登录|登录或注册)/i;
    const hasPasswordInput = Array.from(document.querySelectorAll('input[type="password"]')).some(visible);
    const loginSuspected = loginPath || (text.length < 1800 && (loginWords.test(text) || hasPasswordInput));

    return {
      final_url: finalUrl,
      title,
      text,
      links,
      login_suspected: loginSuspected,
      login_path: loginPath,
      has_password_input: hasPasswordInput,
    };
  });
}

async function hasExpectedAuthCookies(context, rule) {
  if (!rule || !Array.isArray(rule.names) || rule.names.length === 0) return null;
  const nowSec = Date.now() / 1000;
  const domains = Array.isArray(rule.domains) ? rule.domains.map(d => String(d).toLowerCase()) : [];
  const wanted = new Set(rule.names.map(n => String(n).toLowerCase()));
  const cookies = await context.cookies();
  const found = new Set();
  for (const c of cookies) {
    const host = String(c.domain || '').replace(/^\./, '').toLowerCase();
    const name = String(c.name || '').toLowerCase();
    if (!wanted.has(name)) continue;
    if (domains.length > 0 && !domains.some(dom => host === dom || host.endsWith('.' + dom) || host.includes(dom))) continue;
    if (Number.isFinite(c.expires) && c.expires > 0 && c.expires <= nowSec) continue;
    if (!String(c.value || '').trim()) continue;
    found.add(name);
  }
  if (rule.require_all) {
    for (const w of wanted) {
      if (!found.has(w)) return false;
    }
    return true;
  }
  return found.size > 0;
}

async function evaluateSnapWithCookies(context, page, rule, mode, headed) {
  const snap = await snapshot(page);
  const authCookieOk = await hasExpectedAuthCookies(context, rule);
  if (authCookieOk === true && !snap.login_path && !snap.has_password_input) {
    snap.login_suspected = false;
  } else if (authCookieOk === false && (headed || mode === 'inject_cookies')) {
    snap.login_suspected = true;
  }
  return { snap, authCookieOk };
}

async function fillFirstVisible(page, selectors, value) {
  for (const sel of selectors) {
    const loc = page.locator(sel);
    const count = await loc.count().catch(() => 0);
    for (let i = 0; i < count; i++) {
      const item = loc.nth(i);
      if (await item.isVisible().catch(() => false)) {
        await item.fill(String(value || ''));
        return item;
      }
    }
  }
  return null;
}

async function hasVisiblePassword(page) {
  const loc = page.locator('input[type="password"]');
  const count = await loc.count().catch(() => 0);
  for (let i = 0; i < count; i++) {
    if (await loc.nth(i).isVisible().catch(() => false)) {
      return loc.nth(i);
    }
  }
  return null;
}

async function clickFirstVisibleButton(page, regex) {
  const buttons = page.locator('button, [role="button"], input[type="submit"]');
  const count = await buttons.count().catch(() => 0);
  for (let i = 0; i < count; i++) {
    const btn = buttons.nth(i);
    if (!(await btn.isVisible().catch(() => false))) continue;
    const text = ((await btn.innerText().catch(() => '')) || (await btn.getAttribute('value').catch(() => '')) || '').trim();
    if (regex.test(text)) {
      await btn.click().catch(() => {});
      return true;
    }
  }
  return false;
}

async function main() {
  const mode = config.mode || 'read';
  const headed = Boolean(config.headed);
  const waitMs = Number.isFinite(config.wait_ms) ? config.wait_ms : 3000;
  const loginTimeoutMs = Number.isFinite(config.login_timeout_ms) ? config.login_timeout_ms : 180000;
  const scrollSteps = Math.max(0, Math.min(3, Number(config.scroll_steps || 0)));

  let context;
  let prevCookies = null;
  try {
    const proxyServer = config.proxy || process.env.HTTPS_PROXY || process.env.https_proxy || process.env.HTTP_PROXY || process.env.http_proxy || '';
    const noProxy = process.env.NO_PROXY || process.env.no_proxy || '';
    const launchOptions = {
      executablePath: config.browser,
      headless: !headed,
      userAgent: config.user_agent || 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
      viewport: { width: 1280, height: 860 },
      args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-blink-features=AutomationControlled'],
    };
    if (proxyServer) {
      launchOptions.proxy = noProxy ? { server: proxyServer, bypass: noProxy } : { server: proxyServer };
    }
    context = await chromium.launchPersistentContext(config.profile, launchOptions);
    if (mode === 'inject_cookies' && Array.isArray(config.cookies) && config.cookies.length > 0) {
      prevCookies = await context.cookies();
      const defaultExpires = Math.floor(Date.now() / 1000) + 30 * 86400;
      const normalized = config.cookies.map(c => ({
        ...c,
        expires: (Number.isFinite(c.expires) && c.expires > 0) ? c.expires : defaultExpires,
      }));
      await context.addCookies(normalized);
    }

    const page = context.pages()[0] || await context.newPage();
    if (mode === 'form_login') {
      const loginUrl = config.login_url || config.url;
      await page.goto(loginUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });
      await delay(2500);
      const userField = await fillFirstVisible(page, [
        'input[autocomplete="username"]',
        'input[name="text"]',
        'input[type="email"]',
        'input[name*="user" i]',
        'input[name*="email" i]',
        'input[type="text"]',
      ], config.username || '');
      let pwdField = await hasVisiblePassword(page);
      if (!pwdField && userField) {
        await userField.press('Enter').catch(() => {});
        await delay(1200);
        pwdField = await hasVisiblePassword(page);
        if (!pwdField) {
          await clickFirstVisibleButton(page, /next|continue|下一步|继续/i);
        }
        const pwdDeadline = Date.now() + 6000;
        while (!pwdField && Date.now() < pwdDeadline) {
          await delay(400);
          pwdField = await hasVisiblePassword(page);
        }
      }
      if (pwdField) {
        await pwdField.fill(String(config.password || ''));
        await pwdField.press('Enter').catch(() => {});
        await delay(800);
        await clickFirstVisibleButton(page, /log\s*in|sign\s*in|登录|提交/i);
        await delay(4000);
      }
      let postSnap = await snapshot(page);
      if (!postSnap.login_suspected && config.url && config.url !== loginUrl) {
        await page.goto(config.url, { waitUntil: 'domcontentloaded', timeout: 30000 });
        await delay(2500);
      }
    } else {
      await page.goto(config.url, { waitUntil: 'domcontentloaded', timeout: 30000 });
      await delay(Math.min(Math.max(waitMs, 500), 15000));
    }

    let activePage = page;
    let evalState = await evaluateSnapWithCookies(context, activePage, config.expected_auth_cookies, mode, headed);
    let snap = evalState.snap;
    let authCookieOk = evalState.authCookieOk;
    if (headed && (snap.login_suspected || loginTimeoutMs > 0)) {
      const deadline = Date.now() + loginTimeoutMs;
      while (Date.now() < deadline) {
        const livePages = context.pages().filter(p => !p.isClosed());
        if (livePages.length === 0) break;
        activePage = livePages[livePages.length - 1];
        if (!snap.login_suspected && snap.text.length >= 20 && authCookieOk !== false) {
          break;
        }
        await delay(1500);
        const nextLivePages = context.pages().filter(p => !p.isClosed());
        if (nextLivePages.length === 0) break;
        activePage = nextLivePages[nextLivePages.length - 1];
        try {
          evalState = await evaluateSnapWithCookies(context, activePage, config.expected_auth_cookies, mode, headed);
          snap = evalState.snap;
          authCookieOk = evalState.authCookieOk;
        } catch {
          // Page may be mid-navigation during OAuth/redirect; retry next tick.
        }
      }
      if (!activePage.isClosed() && !snap.login_suspected) {
        await delay(1500);
      }
    }

    if (!activePage.isClosed() && !snap.login_suspected) {
      for (let i = 0; i < scrollSteps; i++) {
        await activePage.evaluate(() => window.scrollBy(0, Math.floor(window.innerHeight * 0.85)));
        await delay(1000);
      }
      evalState = await evaluateSnapWithCookies(context, activePage, config.expected_auth_cookies, mode, headed);
      snap = evalState.snap;
    }

    if (mode === 'inject_cookies' && snap.login_suspected && prevCookies !== null) {
      try {
        await context.clearCookies();
        if (prevCookies.length > 0) {
          await context.addCookies(prevCookies);
        }
      } catch {}
    }

    if (mode === 'inject_cookies' || mode === 'form_login') {
      await delay(500);
    }

    const status = snap.login_suspected ? 'login_required' : 'completed';
    process.stdout.write(JSON.stringify({ status, ...snap }));
  } catch (err) {
    process.stdout.write(JSON.stringify({
      status: 'error',
      error: err && err.message ? err.message : String(err),
    }));
  } finally {
    if (context) {
      await context.close().catch(() => {});
    }
  }
}

main();
