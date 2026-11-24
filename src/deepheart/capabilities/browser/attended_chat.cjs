const fs = require('node:fs');
const http = require('node:http');
const { setTimeout: delay } = require('node:timers/promises');

const config = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const { chromium } = require(config.driver);
const signIn = new URL(config.sign_in);
const userMessage = '.fbb737a4';
const assistantMessage = '.ds-assistant-message-main-content';
const chatPlaceholder = /^\s*(?:Message DeepSeek|给\s*DeepSeek\s*发送消息)\s*$/iu;
const challenge = 'input:is([type=password], [type=email], [autocomplete=one-time-code]):visible, '
  + '[role=dialog][aria-modal=true]:visible, iframe[src*=captcha]:visible, iframe[src*="challenges.cloudflare.com"]:visible';
const prompt = `请只回复：${config.marker}`;
const actionTimeout = 2000;
const navigationTimeout = 15000;
const remainingBudget = (limit = navigationTimeout) => Math.max(500, Math.min(limit, config.expires_at * 1000 - Date.now()));

const active = page => !page.isClosed() && Date.now() < config.expires_at * 1000 && !fs.existsSync(config.stop);

function tellController(operation, body = {}) {
  const data = JSON.stringify({ ...body, pause_version: config.pause_version });
  return new Promise((resolve, reject) => {
    const request = http.request({
      hostname: '127.0.0.1', port: config.port, path: `/deepheart-handoff/v1/${operation}`, method: 'POST',
      timeout: actionTimeout,
      headers: { Authorization: `Bearer ${config.token}`, 'Content-Type': 'application/json',
        'Content-Length': Buffer.byteLength(data) },
    }, response => {
      response.resume();
      response.on('error', reject);
      response.on('end', () => response.statusCode === 200 ? resolve() : reject(new Error('Handoff rejected')));
    });
    request.on('error', reject);
    request.on('timeout', () => request.destroy(new Error('Handoff timed out')));
    request.end(data);
  });
}

function chatRoute(page) {
  const destination = new URL(page.url());
  if (destination.origin !== signIn.origin || destination.search || destination.hash) return null;
  if (['/', '/a/chat', '/a/chat/'].includes(destination.pathname)) return { kind: 'new' };
  if (/^\/a\/chat\/s\/[a-zA-Z0-9_-]{6,128}\/?$/.test(destination.pathname)) {
    return { kind: 'thread', path: destination.pathname };
  }
  return null;
}

function hasVisibleMessages(page) {
  const messages = page.locator(`${userMessage}:visible, ${assistantMessage}:visible`);
  return messages.evaluateAll(nodes => nodes.some(node => node.innerText.trim().length > 0));
}

async function awaitComposer(page) {
  const composer = page.getByPlaceholder(chatPlaceholder).and(page.getByRole('textbox'))
    .and(page.locator('textarea:not([name="user query"]):visible'));
  let lastReason;
  let openedNew = false;
  const report = async reason => {
    if (reason === lastReason) return;
    await tellController('progress', { phase: 'waiting_chat', reason });
    lastReason = reason;
  };
  while (active(page)) {
    try {
      const chat = chatRoute(page);
      if (!chat) {
        if (lastReason) await report('chat_page_unavailable');
      } else if (await page.locator(challenge).count()) {
        await report('verification_visible');
      } else {
        const count = await composer.count();
        if (count === 0) {
          await report('composer_missing');
        } else if (count > 1) {
          await report('composer_ambiguous');
        } else if (!await composer.isEditable({ timeout: actionTimeout }).catch(() => false)) {
          await report('composer_not_editable');
        } else if (chat.kind === 'new' && await hasVisibleMessages(page)) {
          await report('existing_conversation');
        } else {
          const field = await composer.elementHandle({ timeout: actionTimeout });
          const empty = await field.evaluate(element => element.value === '');
          if (empty && chat.kind === 'new') {
            await report('composer_ready');
            return field;
          }
          await field.dispose();
          if (!empty) {
            await report('composer_has_draft');
          } else {
            await report('existing_conversation');
            if (!openedNew) {
              openedNew = true;
              await page.goto(new URL('/', signIn).href, {
                waitUntil: 'domcontentloaded', timeout: remainingBudget(),
              });
            }
          }
        }
      }
    } catch {
      // Retry cleanly when a page navigation destroys the execution context.
    }
    await delay(300);
  }
  return null;
}

function exactMessage(page, selector, text) {
  const escaped = text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return page.locator(`${selector}:visible`).filter({ hasText: new RegExp(`^\\s*${escaped}\\s*$`, 'u') });
}

async function awaitReply(page) {
  const user = exactMessage(page, userMessage, prompt);
  const assistant = exactMessage(page, assistantMessage, config.marker);
  let thread = null;
  let matchedAt = null;
  while (active(page)) {
    try {
      const current = chatRoute(page);
      if (!current || (thread !== null && current.path !== thread)) return;
      if (current.kind === 'thread' && !await page.locator(challenge).count() && await user.count() === 1) {
        if (thread === null) {
          thread = current.path;
          await tellController('progress', { phase: 'chat_sent' });
        }
        if (await assistant.count() === 1) {
          matchedAt ??= Date.now();
          if (Date.now() - matchedAt >= 750 && chatRoute(page)?.path === thread) {
            const reply = (await assistant.innerText({ timeout: actionTimeout })).trim();
            if (reply === config.marker && active(page) && chatRoute(page)?.path === thread) {
              await tellController('confirm-chat', { reply });
            }
            return;
          }
        } else {
          matchedAt = null;
        }
      } else {
        matchedAt = null;
      }
    } catch {
      matchedAt = null;
    }
    await delay(300);
  }
}

async function main() {
  if (!/^DEEPHEART-[0-9a-f]{16}$/.test(config.marker)) throw new Error('Invalid chat marker');
  const browser = await chromium.launchPersistentContext(config.profile, {
    executablePath: config.browser, headless: false, chromiumSandbox: true, timeout: 15000,
  });
  const watchdog = setInterval(() => {
    if (Date.now() >= config.expires_at * 1000 || fs.existsSync(config.stop)) {
      browser.close().catch(() => {});
    }
  }, 200);
  watchdog.unref();
  try {
    const page = browser.pages()[0] || await browser.newPage();
    await tellController('ready');
    await page.goto(signIn.href, { waitUntil: 'domcontentloaded', timeout: 25000 });
    const current = new URL(page.url());
    if (current.origin !== signIn.origin || current.pathname !== signIn.pathname) return;
    await tellController('opened');
    const field = await awaitComposer(page);
    if (!field || !active(page) || chatRoute(page)?.kind !== 'new') return;
    await tellController('claim-chat');
    if (!active(page) || chatRoute(page)?.kind !== 'new' || await page.locator(challenge).count()
        || await hasVisibleMessages(page) || !await field.evaluate(element => element.value === '')) return;
    await field.fill(prompt, { timeout: actionTimeout });
    if (!active(page) || chatRoute(page)?.kind !== 'new' || await page.locator(challenge).count()
        || await hasVisibleMessages(page) || !await field.evaluate((element, text) => element.value === text, prompt)) return;
    await field.press('Enter', { timeout: actionTimeout });
    await awaitReply(page);
  } finally {
    clearInterval(watchdog);
    await browser.close();
  }
}

main().catch(() => { process.exitCode = 1; });
