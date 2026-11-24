// Run only inside the Linux sandbox. All network requests are fulfilled by
// the task's one-origin Unix socket capability.
const fs = require('node:fs');
const http = require('node:http');
const { chromium } = require('/opt/deepheart/playwright');

const job = JSON.parse(fs.readFileSync(0, 'utf8'));
const desktop = Array.isArray(job.desktop_fields);
const sensitiveSelector = [
  'input[type=password]', 'input[type=email]', 'input[autocomplete=username]', 'input[autocomplete=current-password]',
  'input[autocomplete=new-password]', 'input[autocomplete=one-time-code]', 'input[autocomplete^=cc-]',
  'input[name*=password i]', 'input[name*=passcode i]', 'input[name=otp i]', 'input[name*=captcha i]',
  'input[name=token i]', '[id*=captcha i]', 'iframe[src*=captcha i]', 'iframe[src*=turnstile i]',
].join(',');
const request = (url, method, cookie) => new Promise((resolve, reject) => {
  const connection = http.request({
    socketPath: '/run/deepheart-web.sock',
    path: url.pathname + url.search,
    method,
    timeout: 9000,
    headers: cookie ? { Cookie: cookie } : {},
  }, (response) => {
    const chunks = [];
    let size = 0;
    response.on('data', (chunk) => {
      size += chunk.length;
      if (size > 4 * 1024 * 1024) connection.destroy(new Error('response too large'));
      else chunks.push(chunk);
    });
    response.on('error', reject);
    response.on('end', () => {
      const headers = {};
      for (const name of ['content-type', 'content-encoding', 'content-security-policy', 'location', 'set-cookie']) {
        const value = response.headers[name];
        if (typeof value === 'string') headers[name] = value;
        else if (name === 'set-cookie' && value && value.length) headers[name] = value.join('\n');
      }
      resolve({ status: response.statusCode, headers, body: Buffer.concat(chunks) });
    });
  });
  connection.on('timeout', () => connection.destroy(new Error('origin timed out')));
  connection.on('error', reject);
  connection.end();
});

const authorized = (url) => url.origin === job.origin && !url.username && !url.password;

const control = (path, value) => new Promise((resolve, reject) => {
  const body = value === undefined ? null : JSON.stringify(value);
  const socket = http.request({
    socketPath: '/run/deepheart-live.sock', path, method: body ? 'POST' : 'GET', timeout: 5000,
    headers: body ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body) } : {},
  }, (response) => {
    let data = '';
    response.setEncoding('utf8');
    response.on('data', (chunk) => {
      data += chunk;
      if (data.length > 64 * 1024) socket.destroy(new Error('live control response too large'));
    });
    response.on('error', reject);
    response.on('end', () => {
      try {
        if (response.statusCode !== 200) throw new Error('the live browser session is unavailable');
        resolve(JSON.parse(data));
      } catch (error) {
        reject(error);
      }
    });
  });
  socket.on('timeout', () => socket.destroy(new Error('live session control timed out')));
  socket.on('error', reject);
  socket.end(body);
});

function truncateUtf8(raw, limit = 96 * 1024) {
  const buf = Buffer.from(raw, 'utf8');
  if (buf.length <= limit) return raw;
  let end = limit;
  while (end > 0 && (buf[end] & 0xc0) === 0x80) end -= 1;
  return buf.subarray(0, end).toString('utf8');
}

async function observe(page) {
  const snapshot = await page.evaluate((selector) => {
    if (document.querySelector(selector)) return { sensitive: true };
    const forms = [...document.forms].filter((form) => form.getClientRects().length);
    const form = forms.length === 1 ? forms[0] : null;
    const controls = form ? [...form.elements].filter((input) => {
      return input instanceof HTMLInputElement && input.getClientRects().length && input.name &&
        !input.disabled && !input.readOnly && ['text', 'search', 'number'].includes(input.type);
    }) : [];
    const fields = controls.map((input) => input.name).filter((name, index, all) => {
      return /^[A-Za-z][A-Za-z0-9_-]{0,48}$/.test(name) && all.indexOf(name) === index;
    });
    const fingerprint = form && form.method === 'get' && fields.length === controls.length && fields.length
      ? { action: form.action, fields }
      : null;
    return {
      title: document.title.slice(0, 160),
      text: (document.body?.innerText || '').trim().slice(0, 24000),
      interaction: Boolean(forms.length),
      reason: 'an interactive form',
      form: fingerprint,
    };
  }, sensitiveSelector);
  if (typeof snapshot.text === 'string') {
    snapshot.text = truncateUtf8(snapshot.text);
  }
  if (typeof snapshot.title === 'string') {
    snapshot.title = truncateUtf8(snapshot.title, 1024);
  }
  return snapshot;
}

function requiresOperator() {
  return { status: 'awaiting_operator', operator_action: 'authentication_required' };
}

async function hasSensitiveControls(page) {
  return page.evaluate((selector) => document.querySelector(selector) !== null, sensitiveSelector);
}

function guardDesktop({ fields, sensitive }) {
  const approved = new Set(fields);
  const selector = `input:is([type=text],[type=search],[type=number],:not([type]))`;
  const isSensitive = () => document.querySelector(sensitive) !== null;
  const regularForm = (form) => form && form.tagName === 'FORM' && form.method === 'get' &&
    new URL(form.action).origin === location.origin;
  const field = (element) => element?.matches(selector) && approved.has(element.name.toLowerCase()) &&
    !element.disabled && !element.readOnly && regularForm(element.form);
  const sheet = new CSSStyleSheet();
  const hidden = ':root {visibility: hidden !important;}';
  sheet.replaceSync(hidden);
  document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
  // The controller calls this only after classifying the loaded document.
  Object.defineProperty(window, '__deepheartRevealOrdinaryPage', {
    value() {
      if (isSensitive()) return false;
      sheet.replaceSync(`:root:has(:is(${sensitive})) {visibility: hidden !important;}`);
      return true;
    },
  });
  const reject = (event) => {
    event.preventDefault();
    event.stopImmediatePropagation();
  };
  for (const name of ['submit', 'paste', 'copy', 'cut', 'drop', 'dragstart', 'contextmenu']) {
    window.addEventListener(name, reject, true);
  }
  for (const name of ['keydown', 'keyup', 'beforeinput']) {
    window.addEventListener(name, (event) => {
      if (isSensitive() || !field(event.target) || event.ctrlKey || event.metaKey || event.altKey ||
          ['Enter', 'Escape'].includes(event.key)) reject(event);
    }, true);
  }
  window.addEventListener('click', (event) => {
    const target = event.target;
    const button = target.closest?.('button[type=button]');
    const label = target.closest?.('label');
    if (isSensitive() || !(field(target) || field(label?.control) || regularForm(button?.form))) reject(event);
  }, true);
}

function unsupportedDesktop() {
  return { status: 'failed', error: 'The local window only supports ordinary same-page query controls.' };
}

async function capture(page, view, state, reason) {
  if (view.sensitive || await hasSensitiveControls(page)) return requiresOperator();
  if (!desktop) {
    const preview = '/browser-state/view.png';
    await page.screenshot({ path: preview, timeout: 6000 });
    if (await hasSensitiveControls(page)) return requiresOperator();
    fs.copyFileSync(preview, '/session/.view.png.tmp');
  fs.renameSync('/session/.view.png.tmp', '/session/view.png');
  }
  const discarded = desktop && state !== 'complete';
  return {
    status: state,
    ...(desktop ? { desktop: true } : {}),
    title: discarded ? '' : view.title,
    text: discarded ? '' : view.text,
    url: discarded ? job.url : page.url(),
    ...(state === 'awaiting_operator' ? {
      reason,
      form: !desktop && view.form && authorized(new URL(view.form.action)) ? view.form : null,
    } : {}),
  };
}

async function handoff(page, view) {
  const expires = job.live_until * 1000;
  let reason = view.interaction ? view.reason : 'live browser requested by the operator';
  while (Date.now() < expires) {
    const snapshot = await capture(page, view, 'awaiting_operator', reason);
    if (snapshot.operator_action) return snapshot;
    const ready = await control('/pause', snapshot);
    while (Date.now() < expires) {
      const command = await control(`/command/${ready.version}`);
      if (command?.action === 'cancel') {
        return { status: 'canceled', desktop, url: job.url, title: '', text: '' };
      }
      if (await hasSensitiveControls(page)) return requiresOperator();
      if (!command) {
        await new Promise((resolve) => setTimeout(resolve, 150));
        continue;
      }
      if (command.action === 'continue') {
        return capture(page, await observe(page), 'complete');
      }
      if (command.action === 'fill') {
        const current = await observe(page);
        if (!current.form || JSON.stringify(current.form) !== JSON.stringify(command.form)) {
          reason = 'the form changed after handoff';
        } else {
          const form = page.locator('form:visible');
          try {
            for (const [field, value] of Object.entries(command.fields)) {
              await form.locator(`input[name="${field}"]:visible`).fill(value, { timeout: 2500 });
            }
            reason = 'the operator edited fields on the live page';
          } catch {
            reason = 'the page could not accept an operator field value';
          }
        }
      }
      view = await observe(page);
      break;
    }
  }
  return capture(page, await observe(page), 'expired');
}

async function main() {
  fs.rmSync('/session/view.png', { force: true });
  const nextStorage = '/session/.storage-next.json';
  fs.rmSync(nextStorage, { force: true });
  const launch = {
    executablePath: job.chromium,
    chromiumSandbox: false,
    headless: !desktop,
    env: { ...process.env, LD_LIBRARY_PATH: '/opt/deepheart/chromium' },
    args: ['--disable-gpu', '--disable-dev-shm-usage', '--disable-background-networking', '--renderer-process-limit=1',
      ...(desktop ? ['--ozone-platform=x11', '--kiosk', '--no-first-run',
        '--window-size=1120,780', '--disable-extensions'] : [])],
  };
  const settings = {
    serviceWorkers: 'block', acceptDownloads: false, viewport: desktop ? null : { width: 1280, height: 900 },
  };
  const cached = '/session/storage.json';
  const persistent = desktop || job.legacy_profile;
  const runtimeProfile = '/browser-state/profile';
  if (job.legacy_profile) {
    fs.cpSync('/session/profile', runtimeProfile, {
      recursive: true,
      filter: (file) => {
        const type = fs.lstatSync(file);
        return type.isDirectory() || type.isFile();
      },
    });
  }
  const browser = persistent ? await chromium.launchPersistentContext(runtimeProfile, { ...launch, ...settings })
    : await chromium.launch(launch);
  try {
    const context = persistent ? browser : await browser.newContext({
      ...settings, ...(fs.existsSync(cached) ? { storageState: cached } : {}),
    });
    let livePaused = false;
    let activeNavigation = null;
    let redirect = null;
    await context.route('**/*', async (route) => {
      const navigation = route.request();
      const url = new URL(navigation.url());
      if (livePaused || !authorized(url) || !['GET', 'HEAD'].includes(navigation.method())) {
        await route.abort('blockedbyclient');
        return;
      }
      try {
        const cookie = await navigation.headerValue('cookie');
        const reply = await request(url, navigation.method(), cookie);
        if ([301, 302, 303, 307, 308].includes(reply.status)) {
          if (url.href !== activeNavigation || !navigation.isNavigationRequest() ||
              navigation.frame() !== page.mainFrame() || !reply.headers.location) {
            await route.abort('blockedbyclient');
            return;
          }
          redirect = new URL(reply.headers.location, url);
          redirect.hash = '';
          if (!authorized(redirect)) {
            await route.abort('blockedbyclient');
            return;
          }
          // Chromium's native redirect would bypass this route. Follow only
          // the main-frame navigation through the same authorized broker.
          const cookies = reply.headers['set-cookie'];
          await route.fulfill({
            status: 200, contentType: 'text/html', body: '',
            headers: cookies ? { 'set-cookie': cookies } : {},
          });
        } else {
          await route.fulfill(reply);
        }
      } catch {
        await route.abort('failed');
      }
    });
    const page = context.pages()[0] || await context.newPage();
    page.on('dialog', (dialog) => dialog.dismiss().catch(() => {}));
    if (desktop) {
      await page.addInitScript(guardDesktop, { fields: job.desktop_fields, sensitive: sensitiveSelector });
      context.on('page', (other) => { if (other !== page) other.close().catch(() => {}); });
    }
    const visit = async (destination) => {
      const seen = new Set();
      const deadline = Date.now() + 12000;
      let next = new URL(destination);
      try {
        for (let hops = 0; hops <= 5; hops++) {
          if (!authorized(next) || seen.has(next.href)) throw new Error('navigation outside the allowed redirect chain');
          seen.add(next.href);
          const remaining = deadline - Date.now();
          if (remaining <= 0) throw new Error('the navigation budget expired');
          activeNavigation = next.href;
          redirect = null;
          const response = await page.goto(next.href, { waitUntil: 'domcontentloaded', timeout: remaining });
          if (redirect) {
            next = redirect;
            continue;
          }
          if (!response || !authorized(new URL(page.url())) ||
              (response.status() >= 400 && !await hasSensitiveControls(page))) throw new Error('origin unavailable');
          return;
        }
        throw new Error('too many redirects');
      } finally {
        activeNavigation = null;
        redirect = null;
      }
    };
    await visit(job.paused_url || job.url);
    let view = await observe(page);
    if (view.sensitive) {
      process.stdout.write(JSON.stringify(requiresOperator()) + '\n');
      return;
    }
    if (job.live_until) {
      livePaused = true;
      if (desktop) {
        const safeForm = view.form && authorized(new URL(view.form.action)) &&
          view.form.fields.every((name) => job.desktop_fields.includes(name.toLowerCase()));
        if (view.interaction && !safeForm) {
          process.stdout.write(JSON.stringify(unsupportedDesktop()) + '\n');
          return;
        }
        if (!(await page.evaluate(() => window.__deepheartRevealOrdinaryPage()))) {
          process.stdout.write(JSON.stringify(requiresOperator()) + '\n');
          return;
        }
      }
      process.stdout.write(JSON.stringify(await handoff(page, view)) + '\n');
      return;
    }
    let changed = false;
    if (job.fields) {
      if (!view.form || JSON.stringify(view.form) !== JSON.stringify(job.form)) {
        changed = true;
      } else {
        const destination = new URL(view.form.action);
        destination.search = new URLSearchParams(job.fields).toString();
        await visit(destination.toString());
        view = await observe(page);
      }
    }
    const pause = changed || (view.interaction && !job.skip);
    const result = await capture(page, view, pause ? 'awaiting_operator' : 'complete',
      changed ? 'the form changed since handoff' : view.reason);
    if (result.status === 'awaiting_operator' && !result.operator_action) {
      const storage = await context.storageState({ indexedDB: true });
      if (await hasSensitiveControls(page)) {
        process.stdout.write(JSON.stringify(requiresOperator()) + '\n');
        return;
      }
      try {
        fs.writeFileSync(nextStorage, JSON.stringify(storage), { mode: 0o600 });
        fs.renameSync(nextStorage, cached);
      } finally {
        fs.rmSync(nextStorage, { force: true });
      }
    }
    process.stdout.write(JSON.stringify(result) + '\n');
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  process.stderr.write(String(error) + '\n');
  process.exitCode = 1;
});
