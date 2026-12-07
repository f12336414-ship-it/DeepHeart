// Persistent interactive Playwright browser session worker for Muse (JSONL over stdin/stdout).
const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');
const { setTimeout: delay } = require('node:timers/promises');

const config = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const { chromium } = require(config.driver);

function writeJsonLine(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}

function sanitizeFilename(name) {
  const base = path.basename(String(name || 'download.bin'));
  const clean = base.replace(/[^A-Za-z0-9._-]+/g, '_').replace(/^_+/, '').slice(0, 120);
  return clean || `download-${Date.now()}.bin`;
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

async function extractFrameData(frame, frameIdx, startIdx, maxElements) {
  return frame.evaluate(({ frameIdx: fIdx, startIdx: sIdx, maxElements: maxEl }) => {
    for (const stale of document.querySelectorAll('[data-dh-idx]')) {
      stale.removeAttribute('data-dh-idx');
    }

    const isVisible = el => {
      if (!el || typeof el.getBoundingClientRect !== 'function') return false;
      const rect = el.getBoundingClientRect();
      if (rect.width <= 1 || rect.height <= 1) return false;
      const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
      if (style) {
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
          return false;
        }
      }
      return true;
    };

    const rawText = (document.body && document.body.innerText) ? document.body.innerText : '';
    const cleanText = rawText.replace(/\n{3,}/g, '\n\n').trim();

    const selector = [
      'a[href]',
      'button',
      'input:not([type="hidden"])',
      'textarea',
      'select',
      '[role="button"]',
      '[role="link"]',
      '[role="tab"]',
      '[role="menuitem"]',
      '[role="radio"]',
      '[role="checkbox"]',
      '[role="option"]',
      '[role="combobox"]',
      '[role="switch"]',
      '[contenteditable="true"]',
      'summary',
      'label[for]',
      '[onclick]',
      '[tabindex]:not([tabindex="-1"])',
    ].join(',');

    const candidates = Array.from(document.querySelectorAll(selector));
    const elements = [];
    const seenEls = new Set();
    let nextIdx = sIdx;

    for (const el of candidates) {
      if (elements.length >= maxEl) break;
      if (seenEls.has(el)) continue;
      seenEls.add(el);
      if (!isVisible(el)) continue;

      const tag = (el.tagName || '').toLowerCase();
      const role = (el.getAttribute('role') || '').trim().toLowerCase();
      const inputType = (el.getAttribute('type') || '').trim().toLowerCase();
      const ariaLabel = (el.getAttribute('aria-label') || '').trim();
      const placeholder = (el.getAttribute('placeholder') || '').trim();
      const nameAttr = (el.getAttribute('name') || '').trim();
      const textVal = ((el.innerText || el.textContent || '') + '').trim().replace(/\s+/g, ' ');
      const labelText = (textVal || ariaLabel || (el.getAttribute('title') || '').trim() || '').slice(0, 120);

      let value = '';
      if (tag === 'input' || tag === 'textarea' || tag === 'select') {
        if (inputType !== 'password') {
          if (tag === 'select' && el.selectedOptions && el.selectedOptions.length > 0) {
            value = Array.from(el.selectedOptions).map(o => (o.textContent || o.value || '').trim()).join(', ');
          } else {
            value = String(el.value || '');
          }
        }
      } else if (el.isContentEditable) {
        value = String(el.innerText || '').trim();
      }
      value = value.slice(0, 100);

      let href = '';
      if (tag === 'a' && el.href) {
        href = String(el.href).slice(0, 200);
      }

      const checked = (inputType === 'checkbox' || inputType === 'radio' || el.getAttribute('aria-checked') === 'true')
        ? Boolean(el.checked || el.getAttribute('aria-checked') === 'true')
        : undefined;
      const disabled = Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true');

      if (!labelText && !placeholder && !nameAttr && !value && !href && tag !== 'input' && tag !== 'textarea' && tag !== 'select') {
        continue;
      }

      const idx = nextIdx++;
      el.setAttribute('data-dh-idx', String(idx));

      const item = { idx, tag };
      if (role && role !== tag) item.role = role;
      if (inputType && tag === 'input') item.type = inputType;
      if (labelText) item.text = labelText;
      if (placeholder) item.placeholder = placeholder.slice(0, 80);
      if (nameAttr) item.name = nameAttr.slice(0, 60);
      if (value) item.value = value;
      if (checked !== undefined) item.checked = checked;
      if (disabled) item.disabled = true;
      if (href) item.href = href;
      if (fIdx > 0) item.frame = fIdx;
      elements.push(item);
    }

    const pathName = location.pathname.toLowerCase();
    const loginPath = /\/(login|signin|sign-in|i\/flow\/login|passport|auth)(\/|$)/.test(pathName);
    const hasPasswordInput = Array.from(document.querySelectorAll('input[type="password"]')).some(isVisible);

    return {
      href: location.href,
      title: (document.title || '').trim(),
      text: cleanText,
      elements,
      nextIdx,
      loginPath,
      hasPasswordInput,
    };
  }, { frameIdx, startIdx, maxElements });
}

async function extractSnapshot(context, activePage, expectedAuthCookies, indexToFrame, recentDownloads) {
  const frames = activePage.frames().filter(f => !f.isDetached());
  indexToFrame.clear();

  let mainHref = activePage.url();
  let mainTitle = await activePage.title().catch(() => '');
  let mainText = '';
  let loginPath = false;
  let hasPasswordInput = false;
  const childTexts = [];
  const allElements = [];
  let nextIdx = 1;
  const maxTotalElements = 80;
  let accessibleFrames = 0;

  for (let fIdx = 0; fIdx < frames.length; fIdx++) {
    const frame = frames[fIdx];
    const remaining = maxTotalElements - allElements.length;
    try {
      const data = await extractFrameData(frame, fIdx, nextIdx, Math.max(0, remaining));
      accessibleFrames += 1;
      for (const item of data.elements || []) {
        indexToFrame.set(item.idx, frame);
        allElements.push(item);
      }
      nextIdx = data.nextIdx || nextIdx;
      if (fIdx === 0) {
        mainHref = data.href || mainHref;
        mainTitle = data.title || mainTitle;
        mainText = (data.text || '').slice(0, 4500);
        loginPath = Boolean(data.loginPath);
        hasPasswordInput = Boolean(data.hasPasswordInput);
      } else if (data.text) {
        const excerpt = data.text.slice(0, 600);
        childTexts.push(`[iframe #${fIdx}] ${excerpt}`);
      }
    } catch {
      // Cross-origin, navigating, or detached frame: skip cleanly.
    }
  }

  let combinedText = mainText;
  if (childTexts.length > 0) {
    const childBlock = childTexts.join('\n').slice(0, 1500);
    combinedText = combinedText ? `${combinedText}\n\n${childBlock}` : childBlock;
  }

  const loginWords = /(sign in to x|log in to x|join x today|create account|sign in|log in|continue with (google|apple|phone)|email or username|phone, email, or username|happening now|扫码登录|请先登录|登录后查看|立即登录|注册或登录|登录或注册)/i;
  let loginSuspected = loginPath || (combinedText.length < 1800 && (loginWords.test(combinedText) || hasPasswordInput));
  const authCookieOk = await hasExpectedAuthCookies(context, expectedAuthCookies).catch(() => null);
  if (authCookieOk === true && !loginPath && !hasPasswordInput) {
    loginSuspected = false;
  } else if (authCookieOk === false && loginWords.test(combinedText)) {
    loginSuspected = true;
  }

  const livePages = context.pages().filter(p => !p.isClosed());
  const tabs = [];
  for (let i = 0; i < livePages.length; i++) {
    const p = livePages[i];
    tabs.push({
      index: i,
      title: (await p.title().catch(() => '')).slice(0, 100),
      url: p.url(),
      active: p === activePage,
    });
  }

  return {
    final_url: mainHref,
    title: mainTitle,
    text: combinedText.slice(0, 5000),
    elements: allElements.slice(0, 80),
    tabs,
    frames_count: Math.max(1, accessibleFrames || frames.length),
    downloads: recentDownloads.slice(-5),
    login_suspected: loginSuspected,
  };
}

async function resolveTargetLocator(activePage, indexToFrame, cmd) {
  if (cmd.element_index !== undefined && cmd.element_index !== null && cmd.element_index !== '') {
    const idx = Number(cmd.element_index);
    const frame = indexToFrame.get(idx);
    if (!frame || frame.isDetached()) {
      throw new Error(`元素索引 #${idx} 已失效或不在当前页面中，请先查看最新快照或执行 snapshot。`);
    }
    const loc = frame.locator(`[data-dh-idx="${idx}"]`).first();
    if ((await loc.count()) === 0) {
      throw new Error(`页面已刷新，元素索引 #${idx} 不再存在，请使用最新快照中的索引。`);
    }
    return { locator: loc, desc: `#${idx}` };
  }

  const sel = String(cmd.selector || '').trim();
  if (sel) {
    for (const frame of activePage.frames().filter(f => !f.isDetached())) {
      const loc = frame.locator(sel).first();
      if ((await loc.count().catch(() => 0)) > 0) {
        return { locator: loc, desc: sel };
      }
    }
    throw new Error(`未找到匹配选择器 "${sel}" 的元素。`);
  }

  const textHint = String(cmd.value || '').trim();
  if (cmd.op === 'click' && textHint) {
    for (const frame of activePage.frames().filter(f => !f.isDetached())) {
      const loc = frame.getByText(textHint, { exact: false }).first();
      if ((await loc.count().catch(() => 0)) > 0) {
        return { locator: loc, desc: `text="${textHint.slice(0, 40)}"` };
      }
    }
  }

  throw new Error('请提供 element_index（推荐）或 selector。');
}

async function main() {
  const downloadsDir = config.downloads_dir ? path.resolve(config.downloads_dir) : null;
  if (downloadsDir) {
    fs.mkdirSync(downloadsDir, { recursive: true, mode: 0o700 });
  }

  const proxyServer = config.proxy || process.env.HTTPS_PROXY || process.env.https_proxy || process.env.HTTP_PROXY || process.env.http_proxy || '';
  const noProxy = process.env.NO_PROXY || process.env.no_proxy || '';
  const launchOptions = {
    executablePath: config.browser,
    headless: config.headed ? false : true,
    acceptDownloads: true,
    userAgent: config.user_agent || 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    viewport: { width: 1280, height: 860 },
    args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-blink-features=AutomationControlled'],
  };
  if (proxyServer) {
    launchOptions.proxy = noProxy ? { server: proxyServer, bypass: noProxy } : { server: proxyServer };
  }

  let context = null;
  const indexToFrame = new Map();
  const recentDownloads = [];
  const attachedPages = new WeakSet();

  const attachPageListeners = page => {
    if (!page || attachedPages.has(page)) return;
    attachedPages.add(page);
    page.on('download', async download => {
      try {
        const fname = sanitizeFilename(download.suggestedFilename());
        const targetDir = downloadsDir || config.profile;
        let outPath = path.join(targetDir, fname);
        if (fs.existsSync(outPath)) {
          const ext = path.extname(fname);
          const stem = path.basename(fname, ext);
          outPath = path.join(targetDir, `${stem}-${Date.now()}${ext}`);
        }
        await download.saveAs(outPath);
        recentDownloads.push({ filename: fname, path: outPath });
        if (recentDownloads.length > 20) {
          recentDownloads.shift();
        }
      } catch (err) {
        console.error('download save error:', err && err.message ? err.message : String(err));
      }
    });
  };

  try {
    context = await chromium.launchPersistentContext(config.profile, launchOptions);
    for (const p of context.pages()) {
      attachPageListeners(p);
    }
    let activePage = context.pages()[0] || await context.newPage();
    attachPageListeners(activePage);
    context.on('page', page => {
      attachPageListeners(page);
    });

    writeJsonLine({ ready: true });

    const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
    for await (const rawLine of rl) {
      const line = String(rawLine || '').trim();
      if (!line) continue;

      let cmd;
      try {
        cmd = JSON.parse(line);
      } catch (err) {
        writeJsonLine({ ok: false, status: 'error', error: `无效的 JSON 指令: ${err.message}` });
        continue;
      }

      const op = String(cmd.op || 'snapshot').trim().toLowerCase();
      if (op === 'close') {
        await context.close().catch(() => {});
        context = null;
        writeJsonLine({ ok: true, status: 'closed', op: 'close' });
        process.exit(0);
      }

      const ensureActivePage = async () => {
        const live = context.pages().filter(p => !p.isClosed());
        if (live.length === 0) {
          activePage = await context.newPage();
          attachPageListeners(activePage);
        } else if (!activePage || activePage.isClosed()) {
          activePage = live[live.length - 1];
        }
        return activePage;
      };

      let actionNote = '';
      try {
        activePage = await ensureActivePage();

        if (op === 'goto') {
          const targetUrl = String(cmd.url || '').trim();
          if (!targetUrl) throw new Error('goto 操作缺少 url 参数。');
          await activePage.goto(targetUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });
          await delay(1200);
          actionNote = `已打开 ${targetUrl}`;
        } else if (op === 'click') {
          const beforePages = new Set(context.pages().filter(p => !p.isClosed()));
          const { locator, desc } = await resolveTargetLocator(activePage, indexToFrame, cmd);
          await locator.scrollIntoViewIfNeeded({ timeout: 5000 }).catch(() => {});
          try {
            await locator.click({ timeout: 10000 });
          } catch (clickErr) {
            await locator.click({ timeout: 5000, force: true }).catch(() => {
              throw clickErr;
            });
          }
          await delay(900);
          const afterPages = context.pages().filter(p => !p.isClosed());
          const newPages = afterPages.filter(p => !beforePages.has(p));
          if (newPages.length > 0) {
            const candidate = newPages[newPages.length - 1];
            await candidate.waitForLoadState('domcontentloaded', { timeout: 8000 }).catch(() => {});
            activePage = candidate;
            await delay(400);
            actionNote = `已点击 ${desc} 并切换到新标签页`;
          } else {
            activePage = await ensureActivePage();
            actionNote = `已点击 ${desc}`;
          }
        } else if (op === 'fill') {
          const { locator, desc } = await resolveTargetLocator(activePage, indexToFrame, cmd);
          const val = String(cmd.value ?? '');
          await locator.scrollIntoViewIfNeeded({ timeout: 5000 }).catch(() => {});
          try {
            await locator.fill(val, { timeout: 10000 });
          } catch {
            await locator.click({ timeout: 5000 });
            await activePage.keyboard.press('Control+A').catch(() => {});
            await activePage.keyboard.insertText(val);
          }
          if (cmd.press_enter) {
            await locator.press('Enter').catch(async () => {
              await activePage.keyboard.press('Enter');
            });
            await delay(900);
          } else {
            await delay(350);
          }
          actionNote = `已在 ${desc} 填入内容${cmd.press_enter ? '并回车' : ''}`;
        } else if (op === 'select') {
          const { locator, desc } = await resolveTargetLocator(activePage, indexToFrame, cmd);
          const val = String(cmd.value ?? '');
          await locator.scrollIntoViewIfNeeded({ timeout: 5000 }).catch(() => {});
          try {
            await locator.selectOption({ label: val }, { timeout: 8000 });
          } catch {
            await locator.selectOption(val, { timeout: 8000 });
          }
          await delay(500);
          actionNote = `已在 ${desc} 选择 "${val}"`;
        } else if (op === 'press') {
          const key = String(cmd.value || 'Enter').trim() || 'Enter';
          await activePage.keyboard.press(key);
          await delay(700);
          actionNote = `已按下按键 ${key}`;
        } else if (op === 'scroll') {
          const dir = String(cmd.direction || 'down').toLowerCase() === 'up' ? -1 : 1;
          const stepsCount = Math.max(1, Math.min(3, Number(cmd.scroll_steps || 1)));
          for (let i = 0; i < stepsCount; i++) {
            await activePage.evaluate(sign => window.scrollBy(0, sign * Math.floor(window.innerHeight * 0.8)), dir);
            await delay(400);
          }
          actionNote = `已向${dir > 0 ? '下' : '上'}滚动 ${stepsCount} 屏`;
        } else if (op === 'wait') {
          const ms = Math.max(300, Math.min(8000, Number(cmd.wait_ms || 2000)));
          await delay(ms);
          actionNote = `已等待 ${ms}ms`;
        } else if (op === 'back') {
          await activePage.goBack({ waitUntil: 'domcontentloaded', timeout: 15000 });
          await delay(700);
          actionNote = '已返回上一页';
        } else if (op === 'switch_tab') {
          const live = context.pages().filter(p => !p.isClosed());
          const idx = Number(cmd.tab_index ?? 0);
          if (!Number.isInteger(idx) || idx < 0 || idx >= live.length) {
            throw new Error(`tab_index=${idx} 越界，当前共有 ${live.length} 个标签页。`);
          }
          activePage = live[idx];
          await activePage.bringToFront().catch(() => {});
          await delay(300);
          actionNote = `已切换到标签页 #${idx}`;
        } else if (op === 'snapshot') {
          actionNote = '已刷新当前页面快照';
        } else {
          throw new Error(`不支持的 browser_op: ${op}`);
        }

        activePage = await ensureActivePage();
        const snap = await extractSnapshot(context, activePage, config.expected_auth_cookies, indexToFrame, recentDownloads);
        const status = snap.login_suspected ? 'login_required' : 'completed';
        writeJsonLine({ ok: true, status, op, action_note: actionNote, ...snap });
      } catch (err) {
        let bestSnap = {};
        try {
          activePage = await ensureActivePage();
          bestSnap = await extractSnapshot(context, activePage, config.expected_auth_cookies, indexToFrame, recentDownloads);
        } catch {}
        writeJsonLine({
          ok: false,
          status: 'error',
          op,
          error: err && err.message ? err.message : String(err),
          ...bestSnap,
        });
      }
    }
  } catch (err) {
    writeJsonLine({
      ok: false,
      status: 'error',
      error: err && err.message ? err.message : String(err),
    });
    process.exitCode = 1;
  } finally {
    if (context) {
      await context.close().catch(() => {});
    }
  }
}

main();
